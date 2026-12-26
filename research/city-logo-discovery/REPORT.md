# City logo discovery: research + benchmark report

Date: 2026-12-26
Scope: research experiment only. No production code or committed assets were changed.

## TL;DR

The current `scripts/fetch_seals.py` finds outdated seals for many catalog cities. On a
29-city Texas benchmark (the 12 catalog entities plus 17 other Texas cities), the current
Wikipedia/Commons seal method returned a **current official logo for 1 of 29 cities (1 of 12
catalog cities)**. It returned a seal for 15 cities; 14 of those seals are not the city's current
primary logo.

Three methods work much better:

| Rank | Method | Found | Current logo | Accuracy of found | Usable (≥400 px or vector, current) | Catalog current (of 12) |
|---|---|---:|---:|---:|---:|---:|
| 1 | **Official-site crawl** (header, CSS, brand pages) | 27/29 | **27** | **100%** | **19/29** | **10/12** |
| 2 | **Official-site metadata** (JSON-LD, touch icon, manifest, `og:image`, favicon) | 27/29 | **22** | **81%** | 5/29 | **10/12** |
| 3 | **Logo CDN by verified domain** (Brandfetch icon + favicon fallbacks) | **29/29** | **22** | **76%** | 14/29 | **9/12** |
| — | Current baseline: Wikipedia/Commons seal search | 15/29 | 15 found / **1 current** | 7% | 1/29 | 0/12 |
| — | Wikidata structured properties (P154/P94/P158) | 12/29 | 3 | 25% | 2/29 | 0/12 |
| — | Web image search restricted to official domain (Bing) | 2/29 | 0 | 0% | 0/29 | 0/12 |

A simple fallback chain **site_crawl → site_metadata → logo_cdn** returns a correct current logo for
**29/29 benchmark cities and 12/12 catalog cities**. 20/29 are ≥400 px or vector (8/12 catalog).
The four catalog logos below 400 px are still correct marks; better-resolution variants often exist
on the same site or brand-asset gallery.

**Recommended choice:** use this as an **onboarding / refresh helper, not a per-build runtime
dependency**. Crawl the official site first, use metadata as fallback, use the CDN only when the
site blocks or hides the logo, and commit the chosen logo + source URL + license note + operator
override into the repo (the existing committed-config source of truth). See
[Choosing between them](#choosing-between-them).

## 1. Current catalog state

`citypods/artwork.py` composites `citypods/assets/seals/<author-key>.png` when present, otherwise it
renders a typographic card. Five catalog entities have committed seals:

- Dallas, Denton, Fort Worth, Denton County, Travis County.

All five are older seals / black-and-white emblems; each city currently uses a different primary
logo on its official site (for example: Dallas' "D City of Dallas" mark, Denton's 2025 rebrand
logo, Fort Worth's longhorn wordmark, Travis County's 2025 "TRAVIS COUNTY" wordmark, Denton
County's "DENTON COUNTY Texas" wordmark). The other 7 catalog entities have no committed seal and
use the typographic card.

## 2. How other projects find government logos (summary)

There is no single authoritative API that returns current official municipal logos with reuse
permission. Good projects treat discovery as **entity resolution + asset verification**:

- **Official municipal brand / communications pages** are the best evidence of the *current* logo
  and usage rules. Examples: [Milwaukee brand guidelines](https://city.milwaukee.gov/doa/initiatives/brandguidelines),
  [Denver logo and seal](https://www.denvergov.org/Community/Share-and-Connect/Digital-Experience/Brand-Guide/Logo-and-Seal),
  [Saint Paul brand guidelines](https://www.stpaul.gov/departments/technology-communications/introducing-stpaulgov-20/brand-guidelines).
  Some cities distinguish a modern "logo" from a formal "seal" and restrict seal use.
- **Official website metadata** is cheap candidate discovery: `schema.org` `Organization.logo`
  ([schema.org/logo](https://schema.org/logo)), JSON-LD, web-app manifest icons, `apple-touch-icon`,
  `rel=icon`, Open Graph `og:image` ([ogp.me](https://ogp.me/)). These are not all logos; favicons
  and `og:image` need checking.
- **Wikidata / Wikimedia Commons** expose structured fields `P154` (logo image), `P94` (coat of arms
  image), and `P158` (seal image) ([P154](https://www.wikidata.org/wiki/Property:P154),
  [P94](https://www.wikidata.org/wiki/Property:P94), [P158](https://www.wikidata.org/wiki/Property:P158)).
  Coverage is good but volunteer-edited data can be stale, missing, or attached to the wrong item
  (we saw Dallas' `P94` return "State Arms of Texas"). Check file license on
  [Commons](https://commons.wikimedia.org/wiki/Commons:Reuse).
- **Logo/brand APIs keyed by verified domain** (Brandfetch, Logo.dev, formerly Clearbit) return
  square icons quickly. They are third-party, not authoritative, and their docs do not guarantee
  municipal coverage or reuse permission ([Brandfetch](https://docs.brandfetch.com/logo-api/parameters),
  [Logo.dev](https://www.logo.dev/docs/api-reference/logo-cdn/get-a-logo),
  [Clearbit migration](https://docs.brandfetch.com/guides/migrate-from-clearbit-logo-api)).
- **Directories / Census records** help resolve the right city and official domain (state municipal
  leagues, Census Government Units / GEOIDs) but are not logo sources
  ([NLC state leagues](https://www.nlc.org/membership/state-municipal-leagues),
  [Census GUS](https://www.census.gov/programs-surveys/gus/data/datasets.html)).
- **Google Knowledge Graph / web image search** is noisy and Google warns the classic Knowledge
  Graph Search API is not for production-critical dependence
  ([overview](https://developers.google.com/knowledge-graph)). Our Bing image-search test agreed:
  2 hits in 29 cities, both photos, 0 correct logos.

**Reuse caution:** U.S. federal-government public-domain rules do not automatically cover municipal
seals/logos, and trademark rules are separate from copyright. Keep a source URL, retrieval date,
license/usage note, and a maintainer override.

## 3. Hypotheses tested (6 methods)

1. **`wiki_seal` — current baseline.** `scripts/fetch_seals.py` logic: Wikipedia article images with
   "seal" in the title, else Commons title guesses/search.
2. **`wikidata` — structured properties.** Resolve the Wikidata item (official-website host or
   Texas description), read `P154` → `P94` → `P158` → `P8972`, fetch the Commons image + license.
3. **`site_metadata` — homepage metadata.** JSON-LD `logo`, web-app manifest icon,
   `apple-touch-icon`, favicon, `og:image` in that priority order.
4. **`site_crawl` — official site header/CSS/brand-page crawl.** Extract all image candidates from
   the homepage and up to 4 linked brand/logo/media/communications pages; include `<img>` header
   logos, CSS `background-image` rules such as CivicPlus `.header-site-logo>a`, `bannerObject`
   header images, `print-header`/`print-logo` assets, inline SVG, JSON-LD and icons. Score by
   logo/brand keywords, header placement, source trust, and resolution; penalize sprites,
   sub-brands/awards/campaigns, tiny thumbnails. Reject blocked/unreachable sites.
5. **`logo_cdn` — domain-keyed brand/favicon services.** Brandfetch search-by-domain icon
   (upgraded to 512 px request), fallback Google favicon 256, icon.horse, unavatar.
6. **`image_search` — web image search filtered to official domain.** Bing Images query, keep only
   results whose image or source page is on the official domain.

## 4. Benchmark database

- **29 cities**: the 12 catalog entities (Addison, Arlington, Austin, Dallas, Denton County,
  Denton, Fort Worth, Gainesville, Pflugerville, San Antonio, Travis County, Waco) plus 17 Texas
  cities (Houston, Plano, Frisco, Garland, El Paso, Amarillo, Corpus Christi, Abilene, Round Rock,
  San Marcos, College Station, Sugar Land, Grand Prairie, Mesquite, Killeen, New Braunfels,
  League City).
- **Ground truth (`ground_truth.json`)**: the current official logo/mark, chosen from the city's
  current official site or brand assets and **visually verified**; accepted alternate official
  lockups are recorded where both exist. Denton's site blocks automated fetch (Cloudflare 403), so
  its current 2025 rebrand logo came from the city's official SmugMug brand-assets gallery linked
  from its Marketing page.
- **Labels (`out/labels.json`)**: each result was visually checked against ground truth:
  `full` = current full logo/wordmark; `icon` = current official icon/monogram only;
  `wrong` = outdated seal, wrong/campaign mark, photo, bad crop, or unreadable tiny favicon;
  `none` = not found/unreachable.
- **Usable** = current mark (`full` or `icon`) and longest side ≥400 px **or** vector SVG.

## 5. Results — catalog images: current used vs found

Current used cover and committed seal are shown beside the current official logo and the three best
methods. Full method comparison (including baseline, Wikidata, image search) is in
`out/sheets/catalog-compare-1.jpg` and `-2.jpg`. All 29 cities are in `out/sheets/matrix-1..3.jpg`.

![Catalog comparison 1](out/sheets/recommendation-1.jpg)
![Catalog comparison 2](out/sheets/recommendation-2.jpg)

Per-city labels for the 12 catalog entities (`full` / `icon` / `wrong` / `none`):

| City | wiki_seal | wikidata | site_metadata | site_crawl | logo_cdn |
|---|---|---|---|---|---|
| Addison | none | none | full | full | full |
| Arlington | none | none | icon | full | wrong (150th campaign) |
| Austin | wrong (seal) | wrong (arms) | full (tiny) | full | full |
| Dallas | wrong (seal) | wrong (State Arms) | full | none (JS site) | icon |
| Denton County | wrong (seal) | none | wrong (seal favicon) | full | full |
| Denton | wrong (old seal) | none | none (site 403) | none (site 403) | full (new logo) |
| Fort Worth | wrong (seal) | wrong (seal) | icon (FW) | full | full |
| Gainesville | none | none | icon | full | full |
| Pflugerville | none | none | icon | full | full |
| San Antonio | wrong (old seal) | wrong (arms) | icon (seal) | full | icon (seal) |
| Travis County | wrong (seal) | wrong (seal) | icon | full | wrong (old seal) |
| Waco | wrong (seal) | wrong (old green W) | icon | full | wrong (old seal) |

## 6. Best methods — pros and cons

### A. Official-site crawl (`site_crawl`) — best quality
- **Pros:** 100% of found results were current official logos (27/27), all full logos; highest
  resolution and often vector SVG; official source; handles the common CivicPlus pattern where the
  header logo is a CSS `background-image` (not an `<img>`); works offline from committed assets once
  chosen.
- **Cons:** fails when the city blocks scripts (Denton: Cloudflare 403) or renders the header via
  JavaScript/a SharePoint template (Dallas); heuristic scoring needs maintenance to avoid
  sub-brands, awards, department marks, campaign logos and sprite sheets (we added explicit
  penalties); some sites only expose small raster logos or white-on-transparent variants; SVG
  rendering on Linux CI needs a renderer such as `cairosvg`/`resvg` (we used macOS Quick Look +
  ImageMagick locally); brand pages are noisy.
- **Catalog:** 10/12 current (misses Dallas, Denton); 7/12 usable ≥400 px/vector.

### B. Official-site metadata (`site_metadata`) — best simple complement
- **Pros:** simple, fast, no HTML heuristics; 27/29 coverage, 22/29 current (81%); 10/12 catalog
  current; finds clean square icons and sometimes a complete logo (`og:image` gave Dallas' current
  "D City of Dallas" at 1200×630 and Grand Prairie's current logo at 1200×360); metadata URLs are
  explicit provenance.
- **Cons:** usually only a favicon/touch icon (only 5/29 are ≥400 px/vector; 15 of 22 current
  results are icon/monogram-only); a stale seal favicon can be returned (Denton County); `og:image`
  can be a photo; 7/29 wrong or unusable (old seal, 16 px favicons, broken square crop); blocked
  sites still fail.
- **Catalog:** 10/12 current; only 2/12 usable ≥400 px/vector.

### C. Logo CDN by verified domain (`logo_cdn`) — best coverage / fallback
- **Pros:** 29/29 coverage; the only method that handled blocked Denton (current 2025 rebrand logo)
  and it also covers JS-only Dallas; many 200–512 px square icons; no scraping of the city site.
- **Cons:** third-party and not authoritative; the free Brandfetch search/CDN endpoint is not an
  official licensed production API (verify terms/pricing before relying on it); 7/29 wrong
  (Arlington 150th-anniversary campaign mark, Travis County old seal, Waco old seal, Houston City
  Hall photo, Frisco 2018 "#1 Best Place" badge, Grand Prairie "GP TX" leaf, New Braunfels 16 px
  fallback); raster only (no vector); some icons sit on opaque photo/background squares (Fort
  Worth sky background, black square backgrounds); no license metadata.
- **Catalog:** 9/12 current; 6/12 usable ≥400 px/vector.

### What not to use as the primary source
- **Wikipedia/Commons seal search (current):** 15/29 found, only Houston's current seal is still the
  current site mark; 0/12 catalog. Good for discovering *a* historic seal, not the current logo.
- **Wikidata:** 12/29 found, 3 current (Houston, Frisco, Grand Prairie); includes wrong claims
  (Dallas `P94` = State Arms of Texas) and old seals; 0/12 catalog.
- **Web image search (Bing):** 2 hits, both photos, 0 logos. Query "official logo" returns skyline
  wallpapers and stock photos. Not useful without a stronger source filter.

## 7. Choosing between them

1. **Recommended: commit-time helper with manual review (best quality).**
   Run `site_crawl` first; if it fails or returns a sub-brand, fall back to `site_metadata`, then
   `logo_cdn`. Show the candidate(s) with source URL and license note. A maintainer picks one and
   commits the PNG (or renders the SVG to PNG at build time) under `citypods/assets/seals/` (or a
   new logos folder), recording source URL, retrieval date, and an override key in the entity YAML.
   This gets 29/29 current marks in the benchmark, keeps the committed config as the source of
   truth, and avoids per-build network dependence and third-party API risk. Keep the existing
   `never overwrite a hand-committed artwork.jpg` rule.
2. **Middle option: automated refresh job with human approval.**
   Periodically re-run the fallback chain, diff the chosen asset, and open a PR only when it
   changes. Same code, but needs scheduled review and caching/monitoring.
3. **Lowest effort: keep current Wikipedia seals + add manual overrides.**
   Fastest to ship, but the benchmark shows the baseline finds the current logo in 1/29 cities;
   this leaves the catalog's 5 outdated seals and 7 typographic covers unchanged unless someone
   sources each logo by hand.

**Caveats / limitations**
- 29 Texas cities is a small sample; city sites vary widely (CivicPlus, Granicus, WordPress,
  SharePoint, Cloudflare/WAF blocks). Results show trends, not a guarantee.
- The official-site methods use the city's current site as the definition of "current"; cities
  sometimes still use a seal as a formal emblem even when a newer logo exists.
- Legal: municipal logos/seals may be protected by trademark/copyright or city usage policies.
  This experiment found assets; it does not grant permission to publish them. Add a license/usage
  note and maintainer review. Keep the project's SSRF gate (`validate_source_url`) on any fetch.
- SVG and white-on-transparent marks need color-aware compositing; our previews show them on a gray
  card, but the current artwork code flattens seals on white.
- No production pipeline, config, committed seal, or artwork files were changed. Everything is
  under `research/city-logo-discovery/`.

## 8. Reproduce / inspect

```bash
cd research/city-logo-discovery
/opt/homebrew/Caskroom/miniconda/base/bin/python3 probe_gt.py   # re-harvest candidates
/opt/homebrew/Caskroom/miniconda/base/bin/python3 build_gt.py   # ground_truth.json
/opt/homebrew/Caskroom/miniconda/base/bin/python3 run_benchmark.py --overwrite
/opt/homebrew/Caskroom/miniconda/base/bin/python3 evaluate.py   # labels + metrics
/opt/homebrew/Caskroom/miniconda/base/bin/python3 report_sheets.py
```

Key files:
- `REPORT.md` (this file)
- `ground_truth.json` — 29-city current-logo database with source URLs/notes
- `out/benchmark/results.json` — per-method per-city result metadata + provenance
- `out/labels.json`, `out/metrics.json` — visual labels and summary metrics
- `out/sheets/recommendation-*.jpg` — catalog: current cover vs current seal vs current official
  logo vs 3 best methods
- `out/sheets/catalog-compare-*.jpg` — full catalog method matrix
- `out/sheets/matrix-*.jpg` — all 29 cities × ground truth + all methods
- `out/ground_truth/`, `out/benchmark/<method>/` — images
