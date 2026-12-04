- **Fort Worth's city-hosted agenda PDFs are unwrapped (#2779).** A viewer redirect that wraps
  a PDF on the city's own `city_website` is now followed. Re-probing on 2026-12-04 showed that
  host serves the PDF to a plain library UA (`200 application/pdf`) while 403ing the project's
  browser UA, so that one hop uses `LIBRARY_USER_AGENT`. Only the city the caller names is
  accepted (`city_website_hosts`: exact host and apex), and a direct city-website URL is still
  refused (review/29).
- **Swagit agenda documents go through the Worker on a denial (#2779).**
  `/videos/{id}/agenda` joins the Worker's accepted path list, and every document fetch uses the
  shared provider-recovery policy, so an agenda URL that gets a Swagit `403` is retried through
  the authenticated Worker instead of being recorded as an unparseable document.
- **Feed-health issues list the documents they name (#2779).** Consolidated issue bodies gain a
  `### Documents` section with each affected feed's per-uid agenda/minutes URLs, carried in the
  hidden state block so a later run keeps them.
- **PrimeGov's compiled documents reach their tenant's storage account (#2779).** A
  `/Public/CompiledDocument` link 302s to `pgwest.blob.core.windows.net/<tenant>/…`, and
  the redirect allowlist now accepts that one hop for the requested tenant's container
  only (verified live 2026-12-04), so Waco's agenda, minutes and packet PDFs are not
  newly refused.
- **A zero-byte agenda settles instead of re-probing forever (#2779).** Austin's stored agenda
  answers `200 application/pdf` with zero bytes; that is now `rejected`/`empty-document` (and the
  OCR probe is skipped) rather than the retryable `ocr-probe-failed`, so the row settles once it
  reproduces under the current pipeline version. A later upload with real bytes changes the
  `document_hash` and starts a fresh assessment (review/29).
- **An audit run without a record store no longer closes issues (#2779).** A state pull that
  restored nothing left the `--city` audit reading no records, and it closed `agenda-quality` with
  "no feed currently fails this check" while those rows were still listed; it now prints
  `SKIP-CLOSE` and leaves the issue for a run that has the records.
