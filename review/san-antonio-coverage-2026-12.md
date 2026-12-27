# San Antonio, TX coverage and selector replay (2026-12-26)

**Status:** config and provider support added; selector replay recorded before publication.

## Sources

- **Swagit current site** `https://sanantoniotx.new.swagit.com/views/55/`: shared feeds read
  `city-council-meetings`, `council-committees`, `past-committees`, and `boards-and-commissions`
  (367 pages). `city-council`, `espanol`, and `asl` views are not fetched directly; their Spanish
  and ASL copies are intentionally outside the English feeds.
- **Swagit legacy site** `https://sanantoniotx.v3.swagit.com/city-council?year=YYYY`: shared feeds
  list years 2007–2017 (623 recordings, 34 Spanish) and 2021 (175 recordings, including budget town
  halls and four v3-only Council labels). The legacy table layout (date after `<br/>` inside the
  title cell) is now parsed by `SwagitProvider`.
- **PrimeGov / OneMeeting companion**
  `https://sanantonio.primegov.com/api/v2/PublicPortal/ListArchivedMeetings?year=YYYY`: 8,302
  meetings 2014–2026, each with compiled documents. `swagitId` is retained as
  `AgendaRecord.video_guid` (numeric id from `videos/<id>`; `events/<id>` rows stay unlinked) so
  agenda links join the matching Swagit episode without creating duplicate episodes.
- **Status checks:** official Council committee roster and the 2025-2029 reorganization memo put
  the scope of the former Municipal Utilities Committee with the full Council; Municipal Utilities
  is absent from Legistar Departments and its last recording is 2025-05-27. Intergovernmental
  Relations was re-established in April 2026; it has recordings through 2026-12-01, a next meeting
  on 2027-01-05, and is listed in Legistar. Current roster:
  <https://www.sa.gov/Directory/Departments/Mayor-Council/Committees>.

**Spanish copies (decided 2026-12-26):** the maintainer confirmed they stay out of the English
feeds, with no separate Spanish feeds for now. A rule in `config/remedy_dispositions.yml` records
this, so the audit does not report them and the remedy does not propose them.

## Selector replay

All 4,361 unique recordings fetched by the 16 shared list URLs were replayed against the 27 feed
selectors with the repository body matcher. Every recording matched exactly one feed or a
documented exclusion. The 27 feeds select 2,952 recordings with no cross-feed overlap. The 1,409
unassigned recordings are 1,347 Spanish-language copies plus 62 excluded ceremonial, test, or
non-meeting program rows.

| Feed (slug suffix after `san-antonio-tx-`) | Recordings | Notes |
|---|---:|---|
| `city-council` | 1,299 | 2017–2026, plus 528 of the 623 legacy 2007–2017 rows; the other 95 legacy rows are 34 Spanish and 61 excluded ceremony/test/program rows |
| `audit-and-accountability-committee` | 73 | Audit / Audit and Accountability |
| `community-health-committee` | 81 | Merged Community Health and Equity, Community Health, and Community Health, Environment and Culture names |
| `economic-and-workforce-development-committee` | 76 | |
| `educational-opportunities-committee` | 11 | |
| `governance-committee` | 61 | |
| `intergovernmental-relations-committee` | 44 | Active |
| `municipal-court-advisory-committee` | 15 | |
| `planning-and-community-development-committee` | 62 | Includes six past-committee rows |
| `public-safety-committee` | 73 | |
| `transportation-and-infrastructure-committee` | 54 | Merged Transportation, Transportation and Mobility, and Transportation and Infrastructure names |
| `municipal-utilities-committee` | 28 | Retired; last recording 2025-05-27 |
| `culture-and-neighborhood-services-committee` | 15 | Retired |
| `innovation-and-technology-committee` | 11 | Retired |
| `planning-and-land-development-committee` | 8 | Retired |
| `winter-storm-preparedness-committee` | 14 | Retired select/emergency preparedness committee |
| `board-of-adjustment` | 169 | Includes Zoning Board of Adjustment labels |
| `building-standards-board` | 177 | Parent feed includes Property Maintenance Code Committee and Subcommittee |
| `planning-commission` | 161 | Excludes its Technical Advisory Committee |
| `planning-commission-technical-advisory-committee` | 25 | |
| `zoning-commission` | 161 | |
| `historic-and-design-review-commission` | 169 | |
| `historic-compliance-and-technical-advisory-board` | 34 | |
| `building-related-and-fire-codes-appeals-board` | 73 | Parent feed includes code subcommittees and Sign Code |
| `southern-edwards-plateau-habitat-conservation-plan` | 44 | |
| `public-input` | 10 | D1–D10 budget town halls (9 recordings) and the FY 2021 HUD public hearing |
| `public-briefings` | 4 | Office of Historic Preservation Buena Vista information meetings and CPS Energy Utility Briefing |

## Selector rules and exclusions

- Every feed uses the same 16 `list_urls`, so all San Antonio feeds share one source key, one
  fetch, one record store, and one media namespace. Selectors use anchored globs with a space
  before `*` (the repository normalizer turns a trailing `*` placeholder into a separate word)
  and `body_exact` for bare labels and labels that have Spanish-suffixed copies.
- Spanish-language copies are excluded by English label selectors. Alternate-language feeds are
  deferred in `ROADMAP.md` and `review/11` §6, with San Antonio as the first candidate target.
- ASL copies (129 in the `asl` view) are excluded. The `city-council` view has one ASL copy
  labeled like the English video (`73662`); that view is not fetched.
- Confirmed exclusions: swearing-in and inauguration ceremonies; ceremonial audio rows;
  `Test`; `San Antonio 311 February 2015`; the standalone `Special Live Q&A` program.
- Board subcommittees stay in their parent board feeds. Planning Commission Technical Advisory
  Committee remains a separate feed because it has its own standing identity.
- Legacy pre-2018 videos resolve playable media, but their pages have no chapter anchors and
  their transcript endpoint returns 204. Deep links and media re-hosting follow the normal Swagit
  path.
- No model evaluation was run for this onboarding. Selector replay evidence is this document;
  the feed configs rely on existing exact/glob body matching and review before merge.
