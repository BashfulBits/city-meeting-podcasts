# City logo review sub-issue flow

Interactive prototype for review: `out/logo-issue-prototype/index.html` (Fort Worth, Arlington,
and Travis County previews).

Production flow: `citypods/city_logos.py` (proposals, covers, approval), `citypods/artwork.py`
(cover rendering), `citypods/logo_review_issues.py` (GitHub sub-issue rendering, B2 upload,
publish, hydration), `scripts/refresh_city_logos.py` (commands), and
`.github/workflows/city-logos.yml` (publish dispatch and closed-issue approval).

## How it connects to the add-city flow

Today the reviewed logo tool writes proposals only to the local, gitignored folder
`.citypods-state/city-logos/proposals/`. Publishing turns the proposal into a GitHub issue for
review: the maintainer can see the images, tick boxes, and keep the decision next to the
add-city request.

Flow:

1. **Onboarding.** After the add-city issue is created, run the logo tool and publish the
   proposal. The child issue is titled `City logo review: <City, ST>` with labels `city-logo`
   and `needs:logo-review`. It links as a native GitHub sub-issue of the matching open
   `Add city: <City, ST>` issue.
2. **Refresh.** When `run_refresh` writes a proposal (`source_changed_proposed`, `proposed`, or
   `missing_source_url_proposed`), the same publisher creates or updates the open `city-logo`
   sub-issue for that entity. `refresh --publish --city <entity>` publishes the selected cities
   only; `--publish` refuses to run without at least one `--city`. `--city` accepts repeatable
   or comma-separated entity slugs/keys, or `all` for every catalog city. Existing catalog
   cities without an add-city issue stay standalone. Run it from the **City logo reviews**
   workflow (`workflow_dispatch` with a `city` input) or locally.

   The workflow also runs on the first of each month with `--city all --publish`, so every
   catalog city gets a source check at least once a month. Approved and override cities only
   fetch their stored source URL; B2 uploads happen only when a proposal is new or changed.
   The review issue marker stores a `digest` of the proposal content. When the open issue
   already has the same digest, `refresh --publish` skips the upload and the issue edit. The
   publisher also closes older duplicate open review issues for the same key and removes
   their `needs:logo-review` label.
3. **Approve.** The maintainer ticks one logo option and optionally the duotone box, then
   closes the review issue. The **City logo reviews** workflow then runs
   `apply-review --body-file <issue-body.md> --base-manifest <main manifest>`, adds the logo
   and manifest entry to the single shared approval branch `feat/city-logo-approvals`, and
   creates or updates its one open PR, then comments the PR link on the issue. Apply runs
   share one concurrency group, so they never push the branch at the same time. If the branch
   exists, the workflow starts from it and also brings in logo entries already merged on
   `main`, so later approvals do not conflict with earlier merges. The PR title and body list
   every pending or changed approval, and the body embeds normal and duotone covers rendered
   from the approved logo for each of them (`pr-cover-normal.jpg`, `pr-cover-duotone.jpg`) so
   the reviewer sees the result before merge. After the PR opens or updates, the workflow
   removes the `needs:logo-review` label from the review issue. Locally, `apply-review <key>
   --body-file <issue-body.md>` does the same without opening a PR. Until then, the active logo
   or legacy seal stays unchanged.

   To retry a failed apply on a closed review issue, run the **City logo reviews** workflow
   with `issue_number` set to that issue and leave `city` empty. If the retry still fails, the
   workflow adds a comment with the error output and reopens the issue so the failure is
   visible.

GitHub REST links sub-issues with the child's numeric database `id` (not the issue number):

```bash
child_id=$(gh api repos/OWNER/REPO/issues -X POST \
  -f title="City logo review: Fort Worth, TX" \
  -F body=@issue.md \
  -f 'labels[]=city-logo' -f 'labels[]=needs:logo-review' --jq .id)
echo "{\"sub_issue_id\": $child_id}" \
  | gh api repos/OWNER/REPO/issues/<add-city-number>/sub_issues -X POST --input -
```

## Issue controls

The issue shows:

- One checkbox per method option (`site_crawl`, `site_metadata`, `logo_cdn`, `seal_search`)
  that the scrapers found, with size, aspect ratio, detected logo colors, city palette, and
  source URL. `seal_search` looks for the city seal on Wikipedia/Commons, so newly onboarded
  cities get a seal option too.
- `Convert logo to duotone` (recolors the logo into a two-color logo with the city palette).
- Both final-cover previews per option (normal and duotone).

The banner always shows the city name and the feed-title part that stays once the city name is
removed (for example "All Meetings" or "Commissioners Court"). There is no third checkbox for
the city name. A light logo (such as a white wordmark) is shown on a brand-color tile in the
option card and in the cover so it stays visible.

GitHub task-list checkboxes are static. A real issue embeds the two preview images in a table.
The HTML prototype makes the boxes interactive so a reviewer can try the combinations before the
production template is fixed. `parse_issue_body` accepts exactly one checked logo option and
ignores checkbox-shaped text outside the fixed decision block.

## Images and persistence

Local files cannot be embedded in a GitHub issue. The production publisher uploads the option
and cover previews to the existing public B2 bucket (`B2_PUBLIC_BASE_URL`) under
`logo-reviews/<entity>/<proposal-stamp>/` and puts those URLs in the issue body. The issue body
keeps a hidden marker:

```html
<!-- citypods:city-logo-review {"entity":"fort-worth-tx","key":"city-of-fort-worth-tx","parent_issue":123,"reason":"existing_seal_review","stamp":"20261226T120000","digest":"0123456789abcdef","options":["site_crawl","site_metadata","logo_cdn"]} -->
```

The publisher also uploads `proposal.json` to the same B2 prefix. A fresh Actions checkout
restores that published proposal from B2 when it applies the issue's checked boxes, so the
approval PR does not depend on local `.citypods-state` files.

Approved manifest entries record the selected `duotone` flag so cover art renders the reviewed
choice. The banner always shows the city name; the default is the normal logo. Approved logos
use their detected logo colors for the normal banner and the city's `City.colors` palette to
recolor the logo into a two-color mark for duotone. Legacy seals keep the configured city colors.

## Commands

```bash
PYTHONPATH=. python scripts/refresh_city_logos.py refresh --city <entity>
PYTHONPATH=. python scripts/refresh_city_logos.py refresh --city <entity> --publish
PYTHONPATH=. python scripts/refresh_city_logos.py refresh --city <entity-a>,<entity-b> --publish
PYTHONPATH=. python scripts/refresh_city_logos.py refresh --city all --publish
PYTHONPATH=. python scripts/refresh_city_logos.py list
PYTHONPATH=. python scripts/refresh_city_logos.py publish <entity> [--parent-issue N]
PYTHONPATH=. python scripts/refresh_city_logos.py apply-review <entity> \
    --body-file issue-body.md --actor <name> --issue-url <url> \
    [--result-file apply-result.json] [--pr-body-file pr-body.md]
PYTHONPATH=. python scripts/refresh_city_logos.py approve <entity> \
    --option <number|method> [--duotone]
```

`publish`, `refresh --publish`, and `apply-review` need B2 and GitHub credentials where they
touch the network (`B2_ENDPOINT`, `B2_KEY_ID`, `B2_APP_KEY`, `B2_BUCKET`,
`B2_PUBLIC_BASE_URL`, `GITHUB_TOKEN`, `GITHUB_REPOSITORY`). The **City logo reviews**
workflow supplies them from repository secrets.

## Prototype files

`out/logo-issue-prototype/index.html` tabs all city prototypes. Each
`out/logo-issue-prototype/<slug>/` folder holds:

- `preview.html` — interactive mock issue with checkboxes and live cover preview.
- `issue.md` / `issue-refresh.md` — proposed GitHub issue bodies for onboarding/legacy review
  and source-changed refresh.
- `option-<n>-<method>.png` — raw candidates.
- `covers/option-<n>-<variant>.jpg` — two full 1400×1400 cover previews per option
  (`normal`, `duotone`).
- `current-cover.jpg` — the existing cover art for comparison.
- `prototype.json` — machine-readable summary.

Rebuild with:

```bash
PYTHONPATH=. python research/city-logo-discovery/prototype_logo_issue.py
```
