# review/29 — Agenda Text Extraction

**Maturity: Shipped (baseline #920; GH#1092 quality/OCR hardening closed) · breakout of [`review/11`](11-technical-design-roadmap.md) §5.1 ·
ROADMAP R3, inserted 2026-07-14, narrowed 2026-07-16**

> **Matured to L3, 2026-07-12** — the maintainer's own stated bar for starting this item ("once R11
> supplies agenda URLs for almost every meeting in the existing feed index") is a *production-execution*
> bar, not a *design-readiness* one: R11's Part A migration (33 Granicus feeds) is designed but not yet
> executed, so that bar isn't literally met in the live catalog yet. Matured the design now anyway,
> matching this session's established pattern of maturing docs ahead of execution (R2/R10 were fully
> designed before R11 shipped either) — implementation should still wait on R11's real link coverage.
>
> **Corrected and expanded, same day.** The original draft excluded "Packet"/backup material, citing
> "hundreds of pages or multi-GB." **That figure was wrong — not a hedge, an actual error.** Checked
> directly: the only "multi-GB" claim anywhere in this session's research is
> `config/feeds/travis-county-tx.yml:12`, describing **source video files**, not agenda packets. No
> packet-size data was ever actually gathered; the earlier §2 stated an unverified assumption as if it
> were a researched fact, which is exactly the failure mode this whole design effort exists to catch.
> Corrected, and the maintainer's follow-up question ("is it feasible, and can text-only extraction stay
> bounded even if the source packet is large?") turned out to have a real, well-grounded yes: `pypdf`
> (already the chosen PDF library) exposes `extract_uris()` for internal PDF links directly, and
> `CivicClerk`'s provider code already carries an unused `"Agenda Packet"` link
> (`citypods/providers/civicclerk.py:64`). Backup/packet material is now in scope (§3a, §5a, §6a) —
> **stored as a genuinely separate artifact from agenda-only text**, per the maintainer's explicit
> requirement, so a consumer can ask for "just the agenda," "just one item's backup," or "just a link,"
> independently.

---

## §1. Problem

R4 (search, `review/13`) and R5 (tags, `review/14`) both want real agenda-document content as an input,
but no code anywhere in this repo extracts text from an agenda document — only a *link* exists in some
cases (`ep.links["agenda"]`), and two of the four current providers (Swagit, CivicPlus) have no agenda
link at all without R11's auxiliary attachment. Both designs currently fall back to chapter/agenda-item
titles (`episode_served_chapters`) as a weaker proxy — real, but short and not always descriptive.

**Scope, unchanged from the L1 sketch:** given a URL R11 already discovered, extract plain text. No URL
discovery (that's R11's job), no LLM synthesis (that's Phase F's "what's being proposed" brief, post-1.0).
This item is text extraction only.

---

## §2. Scope boundary — selective OCR quality gate added by GH#1092

1. **Selective OCR, not blanket OCR.** Native extraction remains the fast path. Suspicious PDFs —
   including image-heavy documents, known viewer/loading placeholders, and implausibly short or
   boilerplate text — receive a bounded Tesseract/Poppler probe. Full OCR runs only when the probe finds
   meaningful visible agenda content. Native-versus-OCR comparison follows the approach documented by
   the open-source [`pdf-text-quality`](https://github.com/hypothesis/pdf-text-quality) project.
   Ambiguous cases fail closed and retain diagnostics rather than publishing plausible-looking text.
2. **No LLM synthesis at this stage.** Output is the extracted plain text itself, consumed as-is by R4/R5.
   No summarization, no structuring, no "what's being proposed" framing — that's explicitly Phase F.
3. ~~**Agenda, not Packet.**~~ **Reversed 2026-07-12 — this exclusion was based on an unverified size
   claim (see the correction note above) and didn't survive scrutiny.** The real reason text-only
   extraction stays bounded even for a large source packet is non-OCR extraction itself (item 1 above):
   a packet's size usually comes from scanned exhibits/drawings/photos, which contribute ~0 extracted
   characters regardless of the source file's byte size. Backup/packet material is now in scope — see §3a
   (inputs), §5a (storage, kept separate from agenda-only text per the maintainer's explicit requirement),
   §6a (extraction/attribution). What's still true and still bounds this: per-item and aggregate
   truncation ceilings (§5a), and fetch-count multiplication is a real, new cost (§11) that the
   agenda-only design didn't have to think about.

---

## §3. Inputs — the two link keys R11 already establishes

- `ep.links["agenda"]` — PDF (or a PDF-redirect target), per `review/15` §B.1's "New link keys" and §E's
  acceptance criteria (`review/15:734-735,1118`).
- `ep.links["agenda_portal"]` — the structured HTML/portal page (Legistar AgendaViewer, OneMeeting/
  PrimeGov `Portal/Meeting`, CivicEngage Agenda Center, etc.), same citations.

Both are optional and independent — a given episode may have one, both, or neither, depending on which
provider/auxiliary-source combination R11 found for that city. Extraction attempts whichever is present;
prefers `agenda_portal` when both exist (structured HTML is generally cleaner to extract than a PDF's
layout-flattened text — no page-break artifacts, no column-order ambiguity), falling back to `agenda` PDF
extraction otherwise.

### §3a. Backup/packet inputs — three sources, three confidence levels (new, 2026-07-12)

Unlike `agenda`/`agenda_portal` (one flat URL per episode, uniform across providers), backup material is
exposed differently by provider, with genuinely different attribution confidence — worth being explicit
about rather than pretending there's one clean mechanism:

| Source | Mechanism | Attribution | Confidence |
|---|---|---|---|
| **`links["agenda_packet"]`** (new key) | CivicClerk already computes this internally (`_FILE_TYPE_LINKS["Agenda Packet"] -> "agenda_packet"`, `citypods/providers/civicclerk.py:64`) but never wires it to `Episode.links` — a one-line gap, not new discovery work. PrimeGov's separate Packet document ID (`review/15` Appendix P) fits the same shape once R11's Part C ships. | **Whole-meeting only** — neither platform exposes per-item packet segmentation | Medium (real URL, but one undifferentiated document) |
| **Internal PDF links** (found during §3's own agenda-PDF fetch) | `pypdf.extract_uris()` on the already-fetched `agenda` PDF — the exact mechanism the maintainer described ("individual links within the PDF that go to each backup item"). No new fetch; a byproduct of parsing a document R3 is already parsing. | **Best-effort, order-based** (§6a) — not geometrically precise | Lower — a heuristic, stated as such |
| **Legistar `EventItems?Attachments=true`** (`EventItemMatterAttachments`, Legistar's *Web API*, distinct from the Calendar.aspx HTML scraping Part A actually uses) | **Not built by this pass — Phase 2, an R11 follow-on** (§13). Genuinely structured, per-item attachment metadata from a real API; the highest-confidence source once wired, but it's new provider-discovery work belonging to R11's Legistar adapter, not this item's extraction concern. | **Per-item, structured** | Highest (once built) |

**Phase 1 (this pass) ships the first two — zero new R11 discovery work required** (CivicClerk's link
already exists in code; internal PDF links are found during extraction, not discovered upstream at all).
Phase 2 (Legistar's structured API) is proposed as a follow-on R11 item (§13, Proposed issues).

---

## §4. New dependencies

**No PDF-parsing or HTML-parsing library exists in this codebase today** (confirmed: no `pypdf`,
`pdfplumber`, `pdfminer`, `beautifulsoup4`, or `lxml` reference anywhere in `pyproject.toml` or
`citypods/`). Two new dependencies, added per `review/22`'s exact contract (§ "Adding or changing a
dependency"):

- **`pypdf`** (pure-Python, MIT, actively maintained) for PDF text extraction. Chosen over `pdfplumber`
  (built on `pdfminer.six` + `Pillow`, better layout/table fidelity but a heavier dependency footprint)
  because agenda PDFs are simple text documents, not tables/forms needing layout-aware extraction — matches
  this project's general "start with the lighter option, escalate only if real samples show it's
  insufficient" posture. If `pypdf`'s extraction proves too lossy against real agenda PDFs once this ships,
  revisit toward `pdfplumber` as a scoped upgrade, not a redesign.
- **`beautifulsoup4`** (stdlib `html.parser` backend — no `lxml` native-code dependency) for portal-page
  text extraction. Government agenda-portal pages carry substantial markup noise (nav, footer, scripts);
  hand-rolled regex/stdlib-only stripping is exactly the kind of "guessing instead of verifying" fragility
  this whole session has learned to avoid, so a real parser is worth the one added dependency.

**Classification (`review/22` table):** both are **output-affecting** — their extraction behavior directly
becomes `agenda_text`, a content-addressed pipeline artifact under `AGENDA_TEXT_PIPELINE_VERSION` (§5).
Add both to the Python-libraries row's output-affecting list alongside `faster-whisper`/`ctranslate2`/
`stable-ts`/`Pillow`, and to `review/22`'s dependency table. A version bump that changes extraction
behavior must bump `AGENDA_TEXT_PIPELINE_VERSION` (agenda-only text) **and/or**
`AGENDA_BACKUP_PIPELINE_VERSION` (backup text, §5a — a separate constant, since the two extraction paths
can evolve independently), per `AGENTS.md`'s pipeline-version-bump contract — same discipline as an
ffmpeg/Whisper-model bump today, just for these two new pipelines.

**No third dependency needed for backup extraction.** `pypdf.PdfReader`'s `extract_uris()` method reads a
page's `/Annots` → `/A` → `/URI` link annotations directly — the exact library already chosen for §4's
PDF text extraction, no new package.

---

## §5. Data model deltas (exact)

1. **New `Episode` fields** (`citypods/models.py`, alongside `transcript_words_url: str | None = None` at
   `:94`):
   - `agenda_text_url: str | None = None` — public CDN URL for the extracted plain-text sidecar. `None`
     means "not yet extracted, or extraction failed" — R4/R5 already treat `agenda_text: null` as a valid,
     expected state (`review/13:579`, `review/14:178-179`), so no new null-handling is needed downstream.
   - `agenda_text_attempts: int = 0` / `agenda_text_last_attempt: str | None = None` — mirrors the
     existing `transcript_timeout_attempts`/`transcript_timeout_last_attempt` pair exactly (same naming
     shape), feeding the backoff helper below rather than inventing a new failure-tracking convention.

2. **New backoff helper** (`citypods/records.py`, alongside `transcript_timeout_backoff_until` at `:143`):
   `agenda_text_backoff_until(ep: Episode) -> datetime | None`, reusing the existing shared
   `_capped_exponential_backoff(base, cap, attempts)` helper (`:85-101`) with new constants
   `AGENDA_TEXT_BACKOFF_BASE = timedelta(days=1)`, `AGENDA_TEXT_BACKOFF_MAX = timedelta(days=14)`. A
   14-day cap (vs. ASR timeout backoff's shorter cadence) reflects this being a low-stakes, low-frequency,
   non-blocking operation — a persistently-broken agenda PDF isn't worth checking more often, but should
   still be re-tried occasionally in case a city re-uploads a cleaner document or R11 discovers a better
   URL later.

3. **Artifact storage** — a sidecar text object, not an inline record field, mirroring the existing
   transcript pattern (`transcript_words_url` is a URL reference; the words themselves live in object
   storage, never inline in `episodes.json`). New key function in `citypods/stages.py`, alongside
   `_transcript_object_key` (`:1268-1269`):
   ```python
   def _agenda_text_object_key(src_key: str, uid: str, recipe: str) -> str:
       return f"agenda/{src_key}/{uid}-agenda-{recipe}.txt"
   ```
   New spec-hash function, mirroring `_provider_transcript_spec_hash`'s raw-byte-identity pattern
   (`:1261-1265`):
   ```python
   def _agenda_text_spec_hash(url: str, content: bytes) -> str:
       blob = AGENDA_TEXT_PIPELINE_VERSION.encode() + b"|" + url.encode() + b"|" + content
       return hashlib.sha1(blob).hexdigest()[:12]
   ```
   Keying on the source `url` **and** raw fetched `content` (not just content) means a URL that starts
   resolving to a different document (an amended agenda republished at the same link) re-extracts rather
   than serving stale cached text — the same "content-addressed, not just URL-addressed" discipline the
   provider-transcript registry already uses.

4. **`AGENDA_TEXT_PIPELINE_VERSION = "3"`** (`citypods/stages.py`, alongside `TRANSCRIPT_PIPELINE_VERSION`
   at `:1231`) — one version constant for this new pipeline, per the existing per-pipeline-version
   convention (`AUDIO_PIPELINE_VERSION`, `TRANSCRIPT_PIPELINE_VERSION`). A bump re-derives only
   `agenda_text`, never transcript/audio/tags.

5. **`ARTIFACT_BLOCKS`** (`citypods/records.py:1021-1023`) gains `"agenda_text"` **and `"agenda_backup"`**
   (§5a — two separate blocks, matching the two separate artifacts). Neither is added to any entry in
   `_LANE_OWNED_BLOCKS` (`:1031-1036`) — no H6b lane owns either (§7), so `protected_blocks_for_lane()`
   correctly includes both in every scoped lane's preserve-set automatically (it computes
   `ARTIFACT_BLOCKS - owned`; an unowned block is preserved by construction). Getting this addition right
   matters concretely: without it, a scoped `transcribe`/`align`/`diarize` lane's whole-record push would
   silently regress a freshly-extracted `agenda_text`/`agenda_backup` back to its prior state — exactly
   the failure class `ARTIFACT_BLOCKS` exists to prevent (per its own docstring precedent for
   `media_availability`).

### §5a. Backup/packet text — a genuinely separate artifact, per the maintainer's explicit requirement

**Direct answer to "should this go in a sidecar rather than blow up episodes.json": yes, and this isn't
a close call.** Every precedent in this codebase for "potentially large per-episode derived text" already
uses the URL-reference-in-record + sidecar-object-in-storage pattern — `transcript_words_url`,
`speakers.json`, and (§5 above) `agenda_text_url` itself. `episodes.json` is the append-only canonical
record store that `load_records`/`merge_persisted` load and diff on every run; keeping it lean isn't
optional hygiene, it's load-bearing for that mechanism's own performance at catalog scale. Backup text —
potentially several items' worth of staff-report/memo prose per episode — follows the same rule agenda
text already does, just more so.

**The separation the maintainer asked for is a distinct artifact, not a distinct storage *mechanism*** —
both `agenda_text` and `agenda_backup` are sidecars, but two different sidecars with two different
version constants, so "send an LLM just the agenda" and "send an LLM one item's backup" are naturally
independent operations (fetch one URL, not the other), and neither's extraction logic changing forces
re-deriving the other.

**New `Episode` field:** `agenda_backup_url: str | None = None` — public CDN URL for a **consolidated
per-episode JSON sidecar** (not one file per backup document — see rationale below), structured:

```json
{
  "version": "<AGENDA_BACKUP_PIPELINE_VERSION>",
  "items": [
    {
      "chapter_index": 3,
      "chapter_title": "Item 7 — Zoning Variance, 412 Main St",
      "label": "Staff Report",
      "source": "internal-pdf-link",
      "source_url": "https://...",
      "text": "extracted plain text, or null if extraction failed/image-only",
      "truncated": false,
      "spec_hash": "abc123def456"
    }
  ]
}
```

- `chapter_index`/`chapter_title` — best-effort attribution to `episode_served_chapters(ep)` (§6a);
  `null`/`null` for the unattributed whole-packet case (`links["agenda_packet"]`, which has no per-item
  structure to attribute against).
- `source` — provenance (`"agenda_packet"` | `"internal-pdf-link"` | `"legistar-attachment-api"` once
  Phase 2 lands), so a consumer or a future debugging pass can tell how confident to be in the
  attribution, per §3a's table.
- `source_url` — **always present, even when `text` is null** — this is what answers the maintainer's
  "sometimes we just want the link" case: a consumer building HTML show-notes/episode-page backup links
  reads this field and never needs to touch `text` at all, and doesn't pay for extraction to get it.
- `text`/`truncated` — `null`/irrelevant when extraction wasn't attempted or failed (image-only exhibit,
  dead link); otherwise the extracted text, truncated against a **per-item** ceiling (propose 20,000
  characters — smaller than agenda-only's 50,000, since a single backup attachment is usually one
  document, not a whole meeting's item list) plus an **aggregate** per-episode ceiling across all items
  (propose 200,000 characters total, truncating additional items once hit) — both concrete but explicitly
  tunable defaults, not deeply researched numbers.
- `spec_hash` — **per-item** content address (`url` + raw fetched bytes, same construction as
  `_agenda_text_spec_hash`), enabling per-item re-extraction skip-checks even though storage is
  consolidated (§6a) — an item whose source is unchanged is copied forward from the previous JSON without
  a re-fetch, only changed/new items cost a network call.

**Why one consolidated JSON object per episode, not one text file per backup document (the
`_agenda_text_object_key`-per-artifact pattern §5 already uses):** bounded object-storage operation
count matters at catalog scale — a meeting with 15 items and 2–3 backup docs each would mean 30–45
separate small objects under the per-artifact pattern, versus one. Matches the existing `speakers.json`
precedent (one consolidated structured JSON per episode holding multiple entries, not one file per
speaker) rather than inventing a new shape. Per-item skip-checking (via each entry's own `spec_hash`)
recovers the fine-grained change-detection the per-artifact pattern would have given "for free," without
the object-count cost.

**New object key function** (`citypods/stages.py`, alongside `_agenda_text_object_key`):
```python
def _agenda_backup_object_key(src_key: str, uid: str, recipe: str) -> str:
    return f"agenda/{src_key}/{uid}-backup-{recipe}.json"
```
`recipe` here is derived from the sorted list of per-item `spec_hash` values (deterministic — changes
if, and only if, at least one item's source content changed), not a single whole-document hash.

**New pipeline version:** `AGENDA_BACKUP_PIPELINE_VERSION = "1"` — independent of
`AGENDA_TEXT_PIPELINE_VERSION` (§4), so a backup-extraction-only bug fix doesn't force re-deriving
already-correct agenda-only text, and vice versa.

**New backoff fields**, mirroring §5 items 1–2 exactly for the independent backup pipeline:
`agenda_backup_attempts: int = 0` / `agenda_backup_last_attempt: str | None = None` on `Episode`, and an
`agenda_backup_backoff_until(ep)` helper reusing the same `_capped_exponential_backoff` machinery with
its own constants (propose the same `1d`/`14d` base/cap as agenda-only — no evidence yet that backup
extraction fails at a meaningfully different rate).

---

## §6. Module / file plan (exact)

**GH#1092 implementation amendment:** the extraction module now owns the shared quality classifier and
`assess_agenda_document()` admission API. The existing native extractors remain the fast path; the
assessment layer invokes bounded Tesseract/Poppler OCR only for suspicious PDFs and returns the quality
envelope consumed by `AgendaTextStage`, chapter extraction, and feed-health auditing.

- **`citypods/agenda_text.py`** — existing extraction module. Two extraction functions:
  - `extract_agenda_pdf(content: bytes) -> str` — `pypdf.PdfReader`, concatenate `page.extract_text()`
    across pages, normalize whitespace.
  - `extract_agenda_html(content: bytes) -> str` — `BeautifulSoup(content, "html.parser")`, strip
    `<script>`/`<style>`/`<nav>`/`<footer>` before calling `.get_text()`, collapse whitespace. No
    provider-specific selectors in a first cut (matches this item's "extraction only, keep it bounded"
    scope) — a generic strip-and-extract, not per-platform scraping logic; Appendix P's per-platform page
    structures are R11's concern (finding the URL), not this item's (reading whatever HTML is there).
  - `extract_agenda_text(agenda_url: str | None, agenda_portal_url: str | None, session) -> str | None` —
    orchestrates: prefer `agenda_portal_url` if present, else `agenda_url`; fetch via the given SSRF-gated
    session; dispatch to the PDF or HTML extractor by content-type; truncate to a bounded ceiling (propose
    50,000 characters — generous for a concise agenda, a hard backstop against any unexpectedly large
    document); return `None` on any fetch/parse failure or near-empty result (fewer than ~200 characters,
    a cheap proxy for "this was a scanned image or an error page, not real agenda text").

### §6a. Backup/packet extraction and attribution (new, 2026-07-12; wired into tagging 2026-07-27)

**2026-07-27 update:** this section's `attribute_links_to_chapters`/`extract_backup_item` had zero
call sites for over two weeks — `AgendaTextStage` reimplemented per-item fetch inline without ever
setting `chapter_index`, so `agenda_item_context()` (`citypods/tags.py`) always returned `{}` in
production, and neither tagger read backup text at all. Found and fixed as part of the R5
calibration pass (real GH #1057/#1062/#1068/#1072/#1076 review) — see the
[review/11 R5 row](11-technical-design-roadmap.md) for the full account. `AgendaTextStage` now
sets real `chapter_index` values, primarily via a new **content-based** attribution
(`attribute_links_by_content`, validated live against real Legistar and Granicus agendas — see
below), with `attribute_links_to_chapters`'s page-position heuristic kept as the documented
fallback for links that don't content-match. The per-item 200,000-character *aggregate* cap this
section originally proposed was deliberately **not** implemented as a fixed character count;
instead, `episode_tag_inputs()`/`llm_tag_suggestions()` fold in the full available backup text and
a real-token pre-flight check (against the LLM route's actual `tpm` budget) is the backstop — see
the review/11 R5 addendum.

Three more functions in `citypods/agenda_text.py`:

- `extract_pdf_links(pdf_content: bytes) -> list[tuple[int, str]]` — `pypdf.PdfReader`, calls
  `extract_uris()` per page, returns `(page_index, uri)` pairs in document order. Pure parsing, no
  fetching.
- `attribute_links_to_chapters(links: list[tuple[int, str]], chapters: list[dict], pdf_page_count: int) ->
  list[tuple[str | None, str | None, str]]` — the chapter-attribution heuristic, **order-based, not
  geometric.** `pypdf` gives page index and URI directly; getting a link's exact position on the page
  (needed for true geometric nearest-heading matching) requires correlating `/Rect` bounding boxes against
  per-line text positions — meaningfully more implementation complexity for a precision gain that isn't
  obviously worth it in a first cut. Instead: assume agenda documents list items and their associated
  links in sequential order (true for essentially every real agenda structure — item 1's materials appear
  before item 2's) and distribute the `len(links)` discovered links proportionally across the
  `len(chapters)` known chapters by document-order position (`link_index / len(links) ≈
  chapter_index / len(chapters)`, roughly). **Explicitly a heuristic, stated as such in the output
  (`source: "internal-pdf-link"` in §5a's schema, distinct from higher-confidence sources) — not
  guaranteed precise, good enough for "which item is this probably about" rather than a hard guarantee.**
  If real extracted data shows this heuristic attributing badly, the fallback is graceful: `chapter_index:
  null` (unattributed, still usable as whole-episode backup context) rather than a wrong attribution
  presented as confident.
- `extract_backup_item(url: str, session) -> tuple[str | None, bool]` — fetch + extract text for one
  backup document (reuses `extract_agenda_pdf`/`extract_agenda_html` by content-type, same as the
  agenda-only path), apply the per-item 20,000-character ceiling (§5a), returns `(text, truncated)`.

**`AgendaBackupStage` is not a separate Stage class** — folded into the same `AgendaTextStage` pass
(below) as a second phase per episode, not a second stage. Both write to independent artifact blocks
(`agenda_text` / `agenda_backup`, §5), so the storage-separation the maintainer asked for is a property
of the *data*, not the *code* — one Stage can own multiple artifact blocks (the existing `audio` lane
already owns both `audio` and `media_availability`, precedent for exactly this shape). Splitting into two
Stage classes would mean re-fetching/re-parsing the same agenda PDF twice (once for agenda text, once to
find its internal links) for no benefit.

- **`citypods/stages.py`** — new `AgendaTextStage`, structurally mirroring `TagsStage`'s planned shape
  (`review/14`): for each episode, if `agenda_text_backoff_until(ep)` is set and in the future, skip; else
  if the current `ep.links` agenda URLs' computed `recipe_hash` matches what's already stored at
  `ep.agenda_text_url`, skip (cheap hash comparison, no network call — the same reuse-check discipline
  every content-addressed stage already uses, and the specific cost concern `review/14` flagged for
  `TagsStage`'s own per-run skip-check); else call `extract_agenda_text(...)` through
  `citypods.http.make_session()` (`citypods/http.py:264-337`, the SSRF gate every other fetch path in this
  codebase already goes through — agenda URLs come from R11's discovery/auxiliary-attachment mechanism,
  externally-sourced by definition, so this is not optional), write the sidecar object on success, update
  `agenda_text_url` + reset `agenda_text_attempts`; on failure, increment `agenda_text_attempts`, stamp
  `agenda_text_last_attempt`, leave `agenda_text_url` as whatever it was before (never clear a
  previously-successful extraction just because a later run's fetch failed transiently). **Second phase,
  same Stage, same episode pass:** if `agenda_backup_backoff_until(ep)` isn't active, gather candidate
  backup URLs (`links.get("agenda_packet")`, plus `extract_pdf_links()`'s output from the agenda-PDF fetch
  already made in phase one — no duplicate fetch), diff each candidate's freshly-computed `spec_hash`
  against the previous `agenda_backup_url` JSON's per-item hashes (§5a), fetch+extract only changed/new
  items via `extract_backup_item(...)` (same `make_session()` SSRF gate), copy unchanged items forward,
  write the consolidated JSON, update `agenda_backup_url`/reset `agenda_backup_attempts` on any successful
  item, or increment `agenda_backup_attempts` only if every candidate failed.
- **`citypods/run.py`** — register `AgendaTextStage` in the feed-only stage list, positioned **after**
  `AudioStage` (per `AGENTS.md:71`'s "feed-only stages run after" rule — this stage never touches audio
  bytes) and **after** R11's `attach_auxiliary_agenda_links` insertion point
  (`SourcePipeline.fetch_merge`, post-`assign_uids`, per `review/15` §B.1) so `ep.links["agenda"]`/
  `["agenda_portal"]` are populated before extraction runs. Must also run **before** R5's future
  `TagsStage` once that item ships, since tags optionally consumes `agenda_text` (`review/14:177-178`).
- **`citypods/compute/base.py`** — **no change.** This is explicitly not an LLM verb (§2 item 3) and
  doesn't touch `InferenceJob`/`Backend` at all — a plain fetch-and-parse Stage, same shape as
  `ChapterStage`/`TimelineStage`, not R2/R12's LLM-adjacent machinery.

---

## §7. Pipeline placement — no dedicated H6b lane

`AgendaTextStage` is **not** added to `LANE_STAGES` (`citypods/stages.py:3092-3097`) — it runs in the
default/full enrich pass on every scheduled run, the same as `chapters`/`timeline`/`remap`, none of which
have dedicated lanes either. Only the GPU/external-dispatch-heavy stages (`audio`, `transcribe`, `align`,
`diarize`) get lane isolation; a lightweight network-fetch-and-parse stage doesn't need it. This does mean
it runs against every episode on every normal scheduled run — the skip-if-unchanged checks in §6/§6a are
what keep that cheap: a whole-document hash comparison for agenda-only text, and a per-item hash
comparison for backup text (so one changed backup item doesn't force re-fetching every other item on the
same episode), neither a re-fetch unless something actually changed.

### §7a. Quality decision and chapter eligibility (GH#1092)

`AgendaTextStage` stores a bounded quality envelope alongside the plain-text sidecar: status, eligibility,
method, reason, pipeline version, source/document identity, native/OCR lengths, page count, confidence,
similarity, truncation, and assessment history. Only `status=accepted` with `eligibility=agenda` may feed
agenda-item or generated-chapter extraction. Genuine short notices remain searchable but are marked
`eligibility=notice`; rejected placeholders and ambiguous documents have no agenda artifact key. Legacy
artifacts without a quality envelope remain readable/searchable for compatibility but are not eligible
for chapter/tag extraction until the gradual backfill assesses them.

The stage version and `AGENDA_TEXT_PIPELINE_VERSION` are bumped together. This re-evaluates existing
agenda artifacts gradually; only suspicious PDFs invoke OCR.

**Probe comparison fixes (#2779).** The OCR probe reads only pages 1, middle and last. It is now
compared with the native text of those same pages, not the whole document. Before, a long native agenda
flagged only for repeated lines (a roster or exhibit list printed under every item) could never reach
the 0.6 similarity threshold. OCR output also keeps Tesseract's line breaks. The content score's item
numbers and titles are line-anchored, so a page joined into one line scored below a sparse scan's
native scrap, and that OCR could never count as materially better. "No action will be taken" (Austin's
one-page quorum notice) is a short-notice phrase; the notice path still needs short, readable native
text. The quality version is not bumped: only rejected documents change, and they are already
re-assessed on the capped agenda backoff, so accepted artifacts are not re-OCRed.

---

## §8. Failure handling & backoff

Extraction failures are categorized as placeholder/low-quality, OCR unavailable, OCR probe/full failure,
ambiguous native-versus-OCR, or fetch/parse failure. Each assessment increments the bounded attempt
history for the same source URL/document hash and applies agenda backoff. A rejection never publishes a
new text artifact. If a different document fails after a previously accepted artifact exists, the stage
retains that last-known-good artifact and quality envelope, placing the rejected assessment in its
``last_assessment`` diagnostic field so chapter eligibility remains stable while the feed-health audit
can still alert on repeated ambiguity. A rejection of the same accepted document, or a rejection with
no accepted artifact, withholds the artifact as specified above. A changed source URL/document hash
starts a fresh history.

The daily feed-health audit reads these persisted diagnostics without fetching or OCRing documents,
using the most recent 90-day assessment window. It
creates or updates one consolidated `agenda-quality` GitHub issue when one episode reaches three actual
rejected assessments, or when a feed reaches three affected episodes or 20% of at least five assessed
episodes. The issue uses the existing stable reconciliation key, `signal:feed-health`,
`type:operations`, `severity:warn`, and `needs:human-verification`; it lists affected episodes and
quality evidence, comments only on state changes, and auto-closes after recovery. One-off failures stay
in records and run history without creating issue noise.

**Terminal rejections (#2779, 2026-12-03).** `ambiguous-native-and-ocr` and `corrupted-native-text`
are deterministic in the document bytes: native extraction and the OCR probe are pure functions of the
file, so re-assessing the same `document_hash` under the same `AGENDA_TEXT_QUALITY_VERSION` can only
reproduce the same rejection. After `AGENDA_TERMINAL_ATTEMPTS` (3) identical rejections the stage marks
the assessment `terminal`, and every later run that finds byte-identical content at the same URL skips
the native-text/OCR pass entirely — the stored verdict, its attempt count and any retained known-good
artifact are left untouched. The audit then **excludes** terminal assessments from `agenda-quality`
(they are still counted as assessed, and reported as an "Excluded: N document(s)" note whenever the
issue fires for other reasons), so a feed whose remaining rejections are all settled can actually
close instead of re-filing the same rows forever. Excluded does not mean invisible: the settled
population is reported by a separate **report-only** `agenda-quality-settled` finding (printed with the
run's findings, listed in the audit script's `_NON_ISSUE_CHECKS`, so it files nothing), so the decision
backlog stays readable after the issue closes. A replaced document (new hash) or a quality-pipeline
version bump starts a fresh assessment, which is the only thing that can change the verdict.
`placeholder-or-low-quality-html` is deliberately **not** terminal: it usually means the fetch landed
on a viewer shell, and both the portal and our unwrap can legitimately change between runs.

That leaves a real decision backlog rather than a bug: for each terminal document, either accept the
native text layer (a scoring change, so a quality-pipeline bump) or widen the OCR budget so the probe
becomes `materially_better`. Those are change-requests against this design, not automated retries, and
they belong in an issue that says so.

---

## §9. Migration / backfill

No dedicated backfill workflow. The bumped `AgendaTextStage` runs as part of the normal enrich phase and
re-evaluates every episode with populated links on following scheduled runs — the same gradual pattern
H12's version-aware re-transcribe and R5's planned `TagsStage` already use, not a special-cased bulk job.
Coverage is naturally bounded by R11's own rollout: an episode
with no `ep.links["agenda"]`/`["agenda_portal"]`/`["agenda_packet"]` yet simply has no extraction
attempted — both URL fields stay `None`, R4/R5 both already treat that as an expected, valid,
additive-not-blocking state.

`feed_content_hash` participation — **resolved differently for the two artifacts, not one open question
anymore:**
- **`agenda_text`**: likely *no* participation — it's consumed by R4's search index and R5's tag input,
  neither of which renders into the podcast feed XML itself. Should still be confirmed against
  `feed_content_hash`'s actual field list (`citypods/records.py`) before implementation, not assumed.
- **`agenda_backup`**: **a real, different case, per the maintainer's own stated consumption model** —
  backup *links* (not necessarily extracted text) are explicitly intended to render into episode
  show-notes/HTML/podcast-feed-notes views (§5a's `source_url` field exists specifically for this). **R3
  itself doesn't render anything** (that's R1's meeting-page/feed-notes rendering, a future consumer) —
  but whichever future stage *does* render backup links into feed output must include `agenda_backup_url`
  (or a stable hash of its content) in that render's own content-hash dependency, or a changed backup
  link set wouldn't trigger a re-render. Noted here as a forward-looking dependency for that future work,
  not something R3 needs to wire itself.

---

## §10. Tests

`tests/test_agenda_text.py`:

- Shared classification recognizes viewer/loading shells, unpublished/error responses, filename/URL-only
  content, genuine short notices, and usable agenda text.
- Native-quality PDFs bypass OCR; suspicious PDFs invoke bounded probe/full OCR, accept clearly superior
  OCR, and fail closed on ambiguous or unavailable OCR. Quality metadata survives record round trips.
- Repeated quality rejection crosses the three-attempt/three-episode feed-health thresholds and resolves
  when the persisted status becomes accepted.

- `extract_agenda_pdf`/`extract_agenda_html` are deterministic and offline (fixture PDF/HTML bytes, no
  network) — a fixture PDF with known text extracts that text; a fixture HTML page with nav/footer/script
  noise extracts only the meaningful body text.
- A near-empty extraction result (simulating a scanned-image PDF) returns `None`, not a near-empty string
  — proves the "treat near-empty as failure" heuristic from §6 actually fires.
- `extract_agenda_text` prefers `agenda_portal_url` over `agenda_url` when both are present.
- `AgendaTextStage` skip-if-unchanged: a second run against an episode whose `agenda_text_url` is already
  set and whose source links are unchanged makes **zero** network calls (mocked session asserts
  `call_count == 0`) — the specific cost concern `review/14` flagged for `TagsStage`'s analogous check,
  tested explicitly here too.
- Backoff: a failed extraction sets `agenda_text_attempts`/`agenda_text_last_attempt`; a second attempt
  within the backoff window is skipped (no network call); an attempt after the window elapses retries.
- `ARTIFACT_BLOCKS`/`protected_blocks_for_lane`: an `agenda_text` block written by the default pass
  survives a subsequent scoped `transcribe`-lane whole-record push untouched — mirrors the existing
  owned-block-preservation tests for `audio`/`transcript`/`media_availability`, the concrete correctness
  case §5 item 5 exists to prevent.
- `AGENDA_TEXT_PIPELINE_VERSION` bump re-derives `agenda_text` only, leaving `transcript`/`audio`/`tags`
  blocks untouched on the same episode — mirrors the existing per-pipeline-version isolation tests.
- Truncation: a fixture agenda document exceeding the 50,000-character ceiling is truncated, not rejected
  outright (partial real content still beats no content for search/tag purposes).

**New, for backup extraction (§6a):**

- `extract_pdf_links` returns `(page_index, uri)` pairs in document order from a fixture PDF with known
  internal links.
- `attribute_links_to_chapters`: a fixture with links evenly distributed across a known chapter list
  attributes each link to the expected `chapter_index`; a fixture with more links than chapters still
  produces a valid (if coarser) distribution rather than an index error.
- `links["agenda_packet"]` present, `agenda`/`agenda_portal` absent: still produces a whole-episode
  (`chapter_index: null`) backup entry — proves packet extraction doesn't require agenda-PDF presence.
- Per-item skip-if-unchanged: a second run where only one of three backup items' source content changed
  re-fetches **only** that item (mocked session asserts `call_count == 1`, not `3` or `0`) — the specific
  behavior §5a/§6a's per-item `spec_hash` design exists to enable, tested explicitly since it's easy to
  accidentally implement as all-or-nothing.
- Per-item and aggregate truncation: a fixture single item exceeding 20,000 characters truncates that
  item; a fixture set of items whose combined text exceeds 200,000 characters truncates the tail items
  (order-preserving — earlier items in document order are kept whole before later ones are dropped/cut).
- `source_url` is always populated even when `text` is `None` (a fixture image-only exhibit) — proves the
  "link-only consumption" case (§5a) doesn't require successful extraction.
- `ARTIFACT_BLOCKS`/`protected_blocks_for_lane`: `agenda_backup` (like `agenda_text`) survives a scoped
  lane's whole-record push untouched — same test shape as the `agenda_text` case, run against the second
  block too, not assumed to follow from the first test passing.
- `AGENDA_BACKUP_PIPELINE_VERSION` bump re-derives `agenda_backup` only, leaving `agenda_text` (and
  everything else) untouched — proves the two pipelines are actually independent, not just documented as
  such.

---

## §11. Risks

- **PDF/HTML parsing is provider-format-dependent** — agenda documents vary in layout/quality across the
  many platforms Appendix P censuses; `pypdf`'s plain-text extraction can produce garbled output on
  complex multi-column layouts. Accepted for a first cut (matches this item's stated minimalism); a
  garbled-but-nonempty extraction still passes the near-empty heuristic and gets stored — worth a future
  quality signal (e.g. a crude "does this look like real prose" heuristic) if telemetry shows it's a
  real problem, not designed preemptively here.
- **New fetch+parse failure surface** — every episode with an agenda link now makes an additional network
  call per scheduled run (until extracted, then it's a cheap skip). Bounded by the same SSRF gate and
  `make_session()` retry/timeout behavior every other fetch path already relies on; no new failure *class*,
  just a new call site.
- **Fetch-count multiplication for backup material (new, real, not present in the agenda-only design)** —
  a meeting with many agenda items and multiple backup docs each means many additional network calls the
  first time it's extracted (bounded to changed/new items on every run after, per §6a's per-item
  skip-check, but the *first* pass per episode is genuinely more expensive than agenda-only extraction
  ever was). Not a reason not to build it — this project already does more per-episode network activity
  for transcription — but a real, honest cost this revision adds that the original design didn't have.
- **Chapter-attribution is a heuristic, not a guarantee (§6a)** — the order-based approach can misattribute
  a link to the wrong item, especially for agendas with irregular structure (consent-agenda blocks, items
  added late, non-sequential internal links). Mitigated by defaulting to `chapter_index: null` when
  uncertain rather than a confident-looking wrong answer, and by `source` provenance tagging so a consumer
  can weight `internal-pdf-link` attributions lower than a future `legistar-attachment-api` one. Revisit
  toward geometric (bounding-box) attribution only if real extracted data shows the order heuristic is
  poor, not preemptively.
- **`feed_content_hash` participation resolved differently per artifact** (§9) — `agenda_text` likely
  doesn't participate; `agenda_backup` plausibly does once a future feed-notes renderer consumes its
  links, a forward dependency for that later work, not this item's own open question anymore.

---

## §12. Acceptance criteria

An episode with a populated `ep.links["agenda"]` or `["agenda_portal"]` gains a non-null `agenda_text_url`
pointing at real extracted text within a few scheduled runs of R11 discovering that link (subject to
extraction succeeding at all). An episode with neither link is unaffected — `agenda_text_url` stays
`None`, no error, no regression to existing chapter-title-proxy behavior in R4/R5. A scoped `transcribe`/
`align`/`diarize` lane run never regresses an already-extracted `agenda_text` block. A repeat run against
an unchanged episode makes no new network calls. `AGENDA_TEXT_PIPELINE_VERSION` bumps re-derive only
`agenda_text`.

**New, for backup material:** an episode with `links["agenda_packet"]` and/or internal PDF links
discoverable in its `agenda` document gains a non-null `agenda_backup_url` pointing at a consolidated
JSON whose entries always carry a `source_url` (even when `text` extraction failed). A repeat run
re-fetches only items whose source content actually changed. `AGENDA_BACKUP_PIPELINE_VERSION` bumps
re-derive only `agenda_backup`, never `agenda_text`. An episode with neither `agenda_packet` nor internal
PDF links is unaffected — `agenda_backup_url` stays `None`, same additive-not-blocking posture as
agenda-only text.

---

## §13. Sequencing

Depends on R11 supplying real agenda-link coverage — **design-complete now, execution should wait** on
R11 Part A's migration actually shipping (currently designed, not yet executed — `review/15` §E). Once
built, feeds R4 (search, additive `agenda_text` field already schema-reserved) and R5 (tags, optional
`agenda_text` input to the LLM-assist path, additive to the `agenda_item_titles` rules-engine input
already in place) — both already designed to consume `agenda_text` as `null`-tolerant and purely additive,
so this item can ship independently of either's own timeline without blocking or being blocked by them.

**Minutes and structured meeting data extension:** Agenda extraction also discovers minutes links. Those
links fill a missing effective `links["minutes"]` only when the provider has not supplied one; provider
links remain canonical and win on every later refresh. The minutes URL is then consumed by the separate
`MinutesTextStage`, which writes minutes text independently from agenda text. Per-item vote records and
member rosters are extracted from that text with evidence/source URLs and become inputs to the later
diarization lane; they are not inferred from audio. Full schema and sequencing are in [`review/30`](30-minutes-text-votes-rosters.md).

**Backup material specifically, phased (§3a):** Phase 1 (`links["agenda_packet"]` consumption + internal
PDF link extraction) ships with this item — zero new R11 discovery work required, since CivicClerk's link
already exists in code and internal-link extraction is a byproduct of extraction already happening. Phase
2 (Legistar's structured per-item `EventItemMatterAttachments` API) is a **proposed follow-on to R11**
(`review/15` Part A), not this item — new provider-discovery work belonging to R11's existing
Legistar/Granicus adapter, orthogonal to R3's own extraction concern. Not blocking; Phase 1's lower-
confidence `internal-pdf-link` attribution already provides real (if imperfect) coverage for Legistar
cities in the meantime.

---

## Proposed GitHub issues (not filed — batch review pending)

1. `citypods/agenda_text.py` — `extract_agenda_pdf`/`extract_agenda_html`/`extract_agenda_text`, plus
   `pypdf`/`beautifulsoup4` added per `review/22`'s dependency contract (output-affecting classification).
2. `Episode` fields (`agenda_text_url`, `agenda_text_attempts`, `agenda_text_last_attempt`) +
   `agenda_text_backoff_until` helper (`citypods/models.py`, `citypods/records.py`).
3. `AGENDA_TEXT_PIPELINE_VERSION` + `_agenda_text_object_key`/`_agenda_text_spec_hash` + `AgendaTextStage`
   (`citypods/stages.py`), registered in `citypods/run.py` after `AudioStage` and after R11's
   auxiliary-link attachment point.
4. `ARTIFACT_BLOCKS` gains `"agenda_text"` (`citypods/records.py`) — no `_LANE_OWNED_BLOCKS` entry needed.
5. Resolve the `agenda_text`/`feed_content_hash` participation question (§9) before/during implementation.
6. **New:** wire CivicClerk's already-existing `_FILE_TYPE_LINKS["Agenda Packet"]` output through to
   `Episode.links["agenda_packet"]` (`citypods/providers/civicclerk.py:62-67` + wherever `_published_links`
   is consumed) — a small, near-zero-risk gap-close, not new discovery logic.
7. **New:** `extract_pdf_links`/`attribute_links_to_chapters`/`extract_backup_item` (§6a) +
   `Episode.agenda_backup_url`/`agenda_backup_attempts`/`agenda_backup_last_attempt` +
   `agenda_backup_backoff_until` + `AGENDA_BACKUP_PIPELINE_VERSION` + `_agenda_backup_object_key` +
   `AgendaTextStage`'s second phase (§6).
8. **New:** `ARTIFACT_BLOCKS` gains `"agenda_backup"` (`citypods/records.py`).
9. **New, Phase 2, proposed as an R11 follow-on, not this item:** Legistar Web API
   `EventItems?Attachments=true` per-item attachment discovery (§3a), feeding `source: "legistar-attachment-api"`
   entries into the same `agenda_backup` JSON shape once built.


## Minutes dead-link terminal state (GH#1727 / #2804, 2026-11)

Addison (`addison-tx`) publishes agendas through Swagit (`/videos/{id}/agenda` redirecting to
`one_meeting_agenda`) with AgendaQuick documents on `agendas.addisontx.gov/agenda_publish.cfm`
(Destiny). Agenda coverage is already 57/58 via Swagit, so no new provider is needed; `config/`
is unchanged. Minutes URLs derived from agenda text for older meetings now 404 (the generic
`agenda_publish.cfm` host path), which kept ~971 episodes in `minutes-text-backoff`.
`MinutesTextStage` marks a URL dead (`minutes_text_dead_url`) after 3 consecutive 404/410 answers (counted per URL; other failures reset the run) and
stops retrying until the URL changes (`minutes-link-dead` quality counter). The exact stored 404 URLs
were not inspectable from the repo; confirm the counter after the next audio run.

## Google viewer redirects to off-host documents (GH#2779, 2026-11)

Granicus `AgendaViewer.php` and `MinutesViewer.php` often answer with a 302 to
`https://docs.google.com/gview?url=<pdf>&embedded=true`. That page is a JavaScript shell; Google
answers it with 200, 204 (empty body) or an error, never with the document. `http.fetch_document_bytes`
reads the wrapped URL and fetches it directly, but only when `http._same_document_origin` accepts the
target host. It accepts:

- the requested host itself;
- any two hosts under `*.granicus.com` (#2782: Pflugerville minutes on `legistar1.granicus.com`);
- **new:** `<customer>.legistar1.com` when the requested host is exactly `<customer>.granicus.com`
  (one DNS label, same label). Fort Worth's `fortworthgov.granicus.com` wraps agendas stored on
  `fortworthgov.legistar1.com`, which CNAMEs to Granicus' legistar cluster. The host is derived from
  the requested host, not read from the redirect, so a viewer can only name its own customer's file
  host. Other customers' hosts, the bare apex, lookalike suffixes and deeper subdomains are refused.

When a stage calls it (`AgendaTextStage`, `MinutesTextStage`), the unwrapped URL must also pass
`validate_source_url` with the city's `allowed_hosts_for_city` list plus that one derived host. The
adapter still checks scheme and resolved IP on every hop. The viewer shell's own status is no longer
checked before unwrapping, so a throttled or empty Google response does not hide the document.

Fort Worth `MinutesViewer.php` wraps `fortworthgov.legistar1.com` minutes the same way (view 9
clip 4717). Those shells were stored with an empty roster and reused at parser version 6, so
`MINUTES_ROSTER_PARSER_VERSION` moves to 7. Reparsing reads the stored text, and a stored shell or
empty body sends the episode back to the provider once (the same mechanism as version 3).

**Not widened, decided:**
- ~~**The city's `city_website` host.**~~ **Widened 2026-12-04 (see below).** One Fort Worth sample
  (City Plan Commission 2025-11-21) wrapped a PDF on `www.fortworthtexas.gov`, which answered
  automated clients with an Akamai `403 Access Denied`.
- **The *direct* city-website document URL stays refused.** `_validated_document_url` keeps rejecting
  a `fortworthtexas.gov` link for a Granicus city; only a viewer-wrapped hop may reach the city's own
  website (`http.fetch_document_bytes(..., wrapped_hosts=…)`). A provider config must not gain the city
  site as a source host.
- **`<customer>.legistar.com`.** No sampled viewer wraps a document there.

## City-website targets widened (2026-12-04)

The 2026-11 decision above said to revisit only if a city-site target proves fetchable. On 2026-12-04
re-probing Fort Worth showed the host is fetchable, but **only with a non-spoofed UA**:

| Request | Result |
|---|---|
| `www.fortworthtexas.gov/.../12-01-2026-legislative-affairs.pdf`, project `USER_AGENT` | `403`, 607-byte Akamai error page |
| the same PDF, no `User-Agent` / `python-requests/2.32` | `200 application/pdf`, 739,362 bytes |
| the same PDF, curl's own UA | `200 application/pdf` |

The project's Chrome UA is a browser identity sent from a non-browser client; the city's Akamai rule
blocks that mismatch, not automated clients as such. The live `AgendaViewer.php` for view 5 clip 6469
still 302s to `docs.google.com/gview?url=<that city-hosted PDF>`, so the existing unwrap covers the
shell; only the target host was refused.

Implemented narrowly:

- `security.city_website_hosts(city_website)` returns exactly the city's `city_website` host and its
  apex (no arbitrary subdomain, unlike `_city_domain_patterns`).
- `stages._wrapped_document_hosts(city)` passes that list as `wrapped_hosts` to the agenda and
  minutes document fetches only. It never widens `_document_allowed_hosts`, so a provider source URL
  still cannot point at the city's own site.
- `http.fetch_document_bytes` accepts a wrapped target on `wrapped_hosts`, re-validates it with
  `validate_source_url(allowed_hosts=allowed_hosts + wrapped_hosts)`, and fetches that one hop with
  `LIBRARY_USER_AGENT` (`requests.utils.default_user_agent()`) instead of `USER_AGENT`. Redirects to
  the city site from a portal that did not name it stay refused.
- A `204`/empty `AgendaViewer.php` answer for a clip is still an empty body, not a document; the agenda
  backoff keeps retrying those, unchanged.

**Swagit agenda documents go through the Worker.** `/videos/{id}/agenda` joins the accepted Worker path
list (worker `PATH_RE`, `swagit_proxy._PATH_RE`, its README and tests), and `fetch_document_bytes` now
gets the page through `provider_request.get`, so a Swagit `403` on an agenda URL is retried through the
authenticated Worker instead of being recorded as an unparseable document.

**Issue bodies list the documents they name.** Consolidated issue bodies gained a `### Documents`
section with each affected feed's per-uid agenda/minutes URLs, kept in the hidden state block so a later
run carries them forward. The guidance already said "the documents below"; nothing was below.

**Same-host targets that were stored empty.** Four of the 20 sampled empty Fort Worth agendas wrap a
`fortworthgov.granicus.com/DocumentViewer.php?file=…pdf` target. The current code unwraps these and
they extract (checked live 2026-11-30, for example view 2 clip 3700, 157 KB PDF, accepted). The
stored `e3b0…` hash is SHA-256 of an empty body, which is Google's 204 answer to a shell that was not
unwrapped. So these are most likely assessments from before same-origin unwrapping shipped
(2026-11-16), still waiting out the agenda backoff of up to 14 days. They need no code change and
should clear on their next retry. Confirm that in the next feed-health audit.

## PrimeGov documents redirect to their tenant's Azure Blob account (GH#2779, 2026-12-04)

A PrimeGov portal compiles agenda/minutes/packet PDFs on demand, so its document link is a redirect
to storage, not the document:

| Request | Result |
|---|---|
| `https://wacotexas.primegov.com/Public/CompiledDocument?meetingTemplateId=1668&compileOutputType=1` | `302` |
| `https://pgwest.blob.core.windows.net/wacotexas/Meetings/338/Agenda_…pdf?sv=…` (short-lived SAS) | `200 application/pdf`, 324,766 bytes |
| the same hop for the Minutes template (1669) | `200 application/pdf`, 2,126,592 bytes |
| the same hop for the Packet template (1670) | `200 application/pdf`, 25,048,646 bytes |

`onemeeting` has no entry in `PROVIDER_HOST_ALLOWLIST` (it validates `portal_url`, then constrains no
host), so the redirect allowlist added on 2026-12-04 refused this hop outright: `document redirect to
https://pgwest.blob.core.windows.net/wacotexas/… is not allowed`. That is a rejection this branch
introduced, not a provider change.

**Accepted:** `http._primegov_storage_target` allows one hop from `<tenant>.primegov.com` to
`<account>.blob.core.windows.net` when the blob URL's first path segment is that same tenant. The
tenant and the account are both read from the URLs (never from a shared list), so a portal can only
reach its own container: another tenant's container, a look-alike storage suffix, the bare apex and a
deeper subdomain are refused. `onemeeting` deliberately gains no host allowlist — its `portal_url` is
a city's own choice, and the redirect is the only provider-derived host.

## What actually cleared GH#2779 (2026-12-04)

Nothing re-assessed those rows, and the document cannot become accepted:

- `https://austintx.new.swagit.com/videos/45598/agenda` `302`s to
  `https://v2.swagit.com/system/agendas/33459/original/document_…pdf`, which `301`s to
  `https://swagit-attachments.granicus.com/archive/agendas/…`, which answers `200 application/pdf`
  with **`content-length: 0`**, `etag: d41d8cd98f00b204e9800998ecf8427e` (MD5 of the empty string)
  and `x-amz-meta-mtime: 1382080134` (2013-10-18). The publisher's stored agenda is a zero-byte
  file: re-assessing it reproduced `rejected`/`ocr-probe-failed` (`native=0`, `ocr=0`)
  byte-for-byte, and that reason never settles. Only a bare `python-requests`/`curl` UA gets a `403` at the first hop; the project
  UA follows the chain (`fetch_document_bytes` returned `b"", "application/pdf"` on 2026-12-04). No
  Worker is involved and no `SWAGIT_PROXY_*` secret is needed.
- The issue closed at `2026-12-04T14:44:19Z` (`stateReason: COMPLETED`) in a `--city austin-tx`
  audit whose `pull_canonical_state` restored nothing (`.citypods-state` is empty), so
  `check_agenda_quality` saw no records and `_reconcile_grouped` closed on empty rows. The body's two
  rows and its `"documents": []` were written by the preceding *Fort Worth* run, which carried
  Austin's out-of-scope rows forward without evaluating them (a fresh row would carry its URL).
- An empty 200 body is now recorded as `rejected`/`empty-document` (`native=0`, `ocr=0`, and no
  OCR probe at all) instead of `ocr-probe-failed`, and `empty-document` is terminal: after three
  reproductions under the current pipeline version the row settles, so the audit stops listing a
  publisher's zero-byte upload as work a human can clear. A later upload that serves real bytes
  changes `document_hash` and starts a fresh assessment. `ocr-probe-failed` stays retryable: a
  runner failure (a crashed OCR tool) may not reproduce, while zero bytes always do.

**Guarded:** `scripts/audit_feeds._sources_with_record_store` plus `reconcile(close_allowed=…)` — a
run that restored no record store for the audited feeds prints `SKIP-CLOSE` instead of closing a
grouped issue or a stale-cohort child, so an empty state directory can no longer read as "every check
is clean". The pipeline writes `sources/<key>/episodes.json` for every configured feed it processes
(even an empty archive), so a feed only lacks one between being added and its first pipeline run.

- The Swagit Worker is only consulted after a denial and sends its own UA; it follows one redirect
  to a same-shape path. An upstream 302 to a cross-path attachment CDN (Austin's chain) is therefore
  refused (`502 upstream redirect refused`), not followed: the Worker must stay a narrow proxy, and
  Austin never reaches it under the project UA.

## OOXML agendas (GH#2989, 2026-12-17)

Fort Worth's `AgendaViewer.php?view_id=5&clip_id=6454` (2026-11-12) and `clip_id=6431`
(2026-10-22) answer `200 text/html` with an 8.1 MB PowerPoint package (`PK` ZIP with
`[Content_Types].xml`, `ppt/presentation.xml` and `ppt/slides/slideN.xml`), not an HTML page or
PDF. Decoding those bytes as HTML yielded 3,000,000 characters of ZIP noise, rejected as
`placeholder-or-low-quality-html` on three records (two `2026-11-12` views, one `2026-10-22`).

`extract_document` sniffs the ZIP magic and requires `[Content_Types].xml` plus
`word/document.xml` (DOCX) or `ppt/presentation.xml` (PPTX) before treating bytes as OOXML.
OOXML detection takes precedence over PDF content-type/URL hints, so a valid PPTX served as
`application/pdf` or from a `.pdf` URL is still read as PPTX. DOCX paragraphs keep tabs and line
breaks; PPTX slides follow `presentation.xml` relationship order. A complete referenced slide
list is authoritative (unreferenced slide files are not appended), and numeric filename order
is used only when the presentation declares no slide IDs. Any invalid presentation metadata or
missing, malformed, encrypted, declaration-bearing or over-budget referenced part rejects the
whole package. Text is bounded by the existing 3,000,000-character cap and per-part/total XML
read limits; the member allowance is reserved before decompression so a failed CRC read still
counts against it, and `<!DOCTYPE`/`<!ENTITY` declarations are rejected through an Expat parser
handler regardless of XML byte encoding. Failures return empty text, never raw ZIP bytes.
`source_type` records `docx` or `pptx`; valid text passes the existing native quality gate and
OOXML hyperlinks are not extracted.

`AGENDA_TEXT_QUALITY_VERSION` stays `3`: OOXML rows were never terminal (`placeholder-or-low-
quality-html` is retryable), so they re-assess on their next due attempt without invalidating
accepted agendas or reopening settled PDF verdicts. Follow-up: reset the three stored rejected
rows (`862a642a89b59724`, `9ab64fc37bcdfe93`, `d5b38c918456f93a`) if their backoff delays the
next retry, and deduplicate the two `2026-11-12` view records separately.
