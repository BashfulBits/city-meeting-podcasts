# 63 — Joint-meeting participant discovery in search and browse

Status: **L3 — development-ready design contract (docs only); no runtime, index or config change in
this PR.** Tracks [GH#2018](https://github.com/BashfulBits/city-meeting-podcasts/issues/2018)
(ROADMAP R8; sits beside [review/32](32-frontend-design-accessibility-funding.md)). Maintainer
confirmed the goal and direction on 2026-11-21: explicit, evidence-backed participant memberships,
independent of canonical page ownership, with deduplicated results and a derived-index rebuild plan.
Implementation is a follow-up PR series (§10); maintainer decisions D1–D5 are resolved in §11.

## 1. Problem (as built today)

- `citypods/search.py` writes one shard per **source** (`source_key(city)`). Each document carries a
  single `body` string (`_record_to_document`: `ep.body or source.body or podcast_title`, cleaned by
  `_clean_body_label`). Body facets/browse (`body`, `bodies`, `body_coverage` in the shard and
  manifest) compare that one literal string. A recording labelled "City Council / Planning and Zoning
  Commission Joint Meeting" therefore appears only under that exact label.
- Feed membership is a different mechanism: `source.body` / `body_any` / `body_exact` /
  `body_includes` selectors (`citypods/bodies.py`) decide which per-body feed a record joins, and
  the approved podcast policy already puts a joint recording in each proven participant's feed.
- Canonical page ownership is a third mechanism: `publication_selection.owner_by_uid` →
  `_city_for_record` chooses the `City` whose slug forms `meeting_page_url` (`/{slug}/{uid}/`).
  Changing it changes the link, never discoverability.

The three concepts are conflated only because discovery reads the label. This design separates them.

## 2. Recommended design (one design)

Add an explicit, append-only **participant-membership record** per joint episode UID, stored beside
(never inside) the raw provider record, and a derived search-document field populated from it.

### 2.1 Concepts kept strictly separate

| Concept | Meaning | Source of truth | Changes by |
|---|---|---|---|
| Official label | What the provider/clerk called the meeting | raw record `body` (untouched) | provider only |
| Canonical page owner | Which feed slug hosts `/{slug}/{uid}/` | `publication_selection` owner plan | owner plan (existing) |
| Participant membership | Which bodies officially took part | new membership ledger (this doc) | evidence-backed append |

No code path may derive one from another. Membership never changes the label or owner; the owner
choice never adds or removes a participant.

### 2.2 Schema

File: `config/joint-participants/<source_key>.jsonl` (committed, one JSON object per line,
append-only; same review path as other ownership proofs). Row:

```json
{
  "schema": 1,
  "uid": "<stable episode UID>",
  "participants": [
    {"body_id": "<registry id>", "label": "Planning and Zoning Commission",
     "status": "proven",
     "evidence": [{"kind": "agenda_header|minutes_roll_call|clerk_notice|provider_title",
                   "ref": "<artifact key or URL>", "quote_hash": "<sha256 of excerpt>",
                   "captured": "2026-11-29"}]}
  ],
  "official_label": "<copy of record body at proof time, for audit only>",
  "decided_by": "maintainer|reviewed-pr",
  "seq": 1,
  "supersedes": null,
  "recorded": "2026-11-29"
}
```

Rules:

- `body_id` references a body registry entry (feed slug or `bodies` id), never a free-text label or
  selector. A participant must resolve to a configured body in the same city.
- `status` is `proven` or `unproven`. Only `proven` rows are indexed. `unproven` is recorded (with
  the reason in `evidence`/`note`) so the sweep and later reviewers see that the question was asked;
  it is never displayed.
- **Append-only.** Corrections add a row with higher `seq` and `supersedes: <seq>`; the latest
  non-superseded row per UID wins. Rows are never edited or deleted.
- Missing UID row ⇒ no participant data ⇒ the document behaves exactly as today (label only).
- Evidence must be one of the listed official kinds. **Not admissible:** agenda topic text,
  overlapping commissioner/councilmember rosters, a generic `body`/`body_any` selector match, or one
  recording that bundles separately convened, separately noticed proceedings (e.g. a Council meeting
  followed by a P&Z meeting in one video). Bundled proceedings stay single-body, or are handled by
  the existing segmentation/exclusion path, not this ledger.
- A validator (`citypods/joint_participants.py`) rejects: unknown UID, unknown body_id, duplicate
  participant, `proven` without evidence, evidence kind outside the allow-list, seq gaps, a
  `supersedes` that does not exist, and any participant label added by selector inference.

### 2.3 Proven vs unproven vs historical

Historical joint meetings whose identity or proof is unresolved belong to the approved
unresolved-recording sweep. They get **no ledger row** (or an `unproven` row if the sweep records one).
The index builder never back-fills membership from labels, so these cases stay out until a human
appends a `proven` row. Tests assert an unresolved historical UID stays label-only.

## 3. Search and browse behaviour

- **One result per stable UID.** Index documents stay one-per-UID (current invariant). Participation
  is a field, not extra documents, so there is nothing to deduplicate inside a shard. Across shards
  (a UID reaching two sources via per-body feeds) the client and any server-side merge key on
  `uid`; the document with the canonical owner's `page_url` wins.
- **New document fields** (schema bump 3→4, additive): `participants`: list of
  `{body_id, label}` (proven only, sorted), and `official_label` (= today's `body`). `body` is
  unchanged so old clients and cached data keep working.
- **Filtering/browse.** A body facet selects documents where `body_id ∈ participants ∪ {own body}`.
  The same meeting therefore shows under Council *and* P&Z (and CPAC for the three-body case) with a
  single card per UID in any combined result set. Facet counts count UIDs once per facet value, and
  an "all bodies" total counts each UID once.
- **Presentation.** Card shows the retained official label as title context plus a "Participating
  bodies: Council · P&Z" line (text, not colour/icon only, per review/32 a11y rules). When the user
  has filtered to one body, the card is the same card; the participant line is why it matched.
- **Links.** The result links to `page_url` from the canonical owner. It is identical regardless of
  which body filter surfaced it, and stable across owner changes only in the sense that the owner
  plan already governs it; membership adds no URL.
- **Text search.** Per D5, participant labels are filter-only and additive; they are not added to
  ranking fields. A body filter is a union: ledger participant match OR existing label/selector/text
  match, so a wrong or missing participant row never eliminates a candidate.

## 4. Derived index rebuild plan

- Membership enters `_record_to_document` (via a small loader keyed by `source_key`), adds
  `participants`/`official_label`, and feeds `_search_record_inputs` and `_shard_hash` so changing a
  ledger row invalidates only the affected UID's document and its shard.
- Versioning: `SEARCH_SCHEMA_VERSION` 3→4 (additive fields, readers tolerate absence);
  `SEARCH_CACHE_VERSION` "4"→"5" so partial/shard caches rebuild once. Rebuild is
  backfill-free: UIDs without ledger rows hash unchanged apart from the version bump.
- **Shard size.** Participants add ≤ ~150 bytes per joint document (a handful of rows per city per
  year). Existing limits stay: `SHARD_SOFT_GZIP_BYTES` 1 MB (warn, `size_warning`) and
  `SHARD_HARD_GZIP_BYTES` 2 MB (fail). The PR that bumps the version must report before/after
  `shard_gzip_bytes` for every shard in the PR body; any shard within 5% of the soft limit blocks
  until reviewed. Membership is never duplicated into a second shard (that would double text bytes);
  cross-source discovery uses the small manifest `bodies`/`body_coverage` plus per-UID `uid` merge.
- **Build cost.** One extra JSONL read per source per build (small file, parsed once, cached by file
  hash). No new artifact reads, transcript scans or network. Expected cost: negligible versus
  existing agenda/transcript reads; verified by timing a full-index build before/after.
- **Manifest.** `body_coverage` and `bodies` gain participant bodies so the facet list is complete
  without loading every shard. Old manifests remain readable.
- **Rollback.** Remove/ignore the field in the client; the ledger and old fields remain valid.

## 5. Invariants: what does not change

UIDs, hosted audio (content-addressed), raw provider records, `records` JSONL, feed URLs,
`enclosure` URLs, and the feed-membership selectors in config are untouched. The ledger is read-only
input to the search builder only; this design adds no write path to `records`, audio, or feeds. A
joint recording continues to appear in each proven participant's feed under the approved policy;
aligning feed membership with the ledger is explicitly **out of scope** (see §11, decision D3).

## 6. Test plan

Fixtures (synthetic, no network): a Council/P&Z joint UID and a Council/P&Z/CPAC three-body UID, each
with a ledger row; a Council-only meeting; a P&Z-only meeting; a meeting whose agenda mentions P&Z
topics; a meeting sharing commissioners with P&Z; a generic-selector match; a bundled Council+P&Z
video with separate proceedings; a historical unresolved joint UID.

1. **Positives:** joint UID returned under Council, under P&Z, and (three-body) under CPAC; official
   label retained; participants list sorted and complete.
2. **Negatives:** the agenda-topic, overlapping-roster, generic-selector, bundled-proceedings and
   unresolved-historical fixtures produce `participants` absent/own-body only and do not appear under
   the other body filter.
3. **Filtering/browsing (D5):** a document matching on another field but with a missing or wrong
   participant label stays in results (union semantics); body facet with one, two and all bodies; facet counts count a UID once;
   the "all bodies" total equals distinct UID count.
4. **Dedup:** a UID present in two source shards yields one result; the canonical owner's `page_url`
   wins; order is deterministic.
5. **Stable links:** `page_url` identical under every body filter; changing the owner changes only
   the link, not `participants`; changing participants never changes `page_url`.
6. **Validator:** every rejection rule in §2.2, append-only seq/supersedes behaviour, unproven rows
   never indexed.
7. **Index:** version bump invalidates caches once; a ledger edit rebuilds only the affected shard;
   shard sizes stay under soft/hard limits on a golden fixture; old-schema shard still loads.
8. **Invariants:** golden test that records, UIDs, enclosure and feed XML are byte-identical before
   and after the change.
9. **Accessibility (with R8 UI):** participant line is text; filter result announces count via the
   existing `aria-live` region.

## 7. Rejected alternatives

| Alternative | Why rejected |
|---|---|
| Infer participants by parsing the label ("A / B Joint") | Labels are provider free text; breaks on abbreviations, punctuation, and bundled proceedings; violates "no inference". |
| Infer from agenda topic, rosters or selector match | Explicitly forbidden by the acceptance criteria; produces false positives. |
| Duplicate the document into each participant's shard | Violates one-result-per-UID, inflates shards toward the 1/2 MB limits, creates divergent copies. |
| Change `body` to a list | Breaks every reader of `body`, cache hashes and `body_coverage`; no gradual rollout. |
| Store participants in the raw record or feed config | Mutates raw/append-only data or conflates feed selectors with discovery; couples to ownership. |
| Derive participants from page owner | Reintroduces the exact bug: choosing Council hides P&Z. |
| Server-side/DB join at request time | Site is static; adds runtime infra for a handful of documents. |

## 8. Operations

The ledger is edited by PR only. A CLI helper (`python -m citypods.cli joint-participants propose
<uid> --body ...`) emits a candidate row with evidence excerpts for human review; it never writes
`proven` automatically. CI runs the validator on the changed ledger files.

## 9. Open data work (not this design)

Populating real rows (Council/P&Z first, then CPAC) is data entry by PR after the machinery lands;
the unresolved historical sweep decides its own cases.

### 9.1 Seed status (step 3, 2026-11-29): no rows added

No row was added because none could be verified from retained repo data or without a live provider
call, and an uncertain case gets no row. Candidates found in config (`body_includes` on
`config/feeds/addison-tx-planning-and-zoning-commission.yml`; selector inclusion alone is not
admissible evidence): Swagit GUID 295839 and 310072 ("Joint CPAC, P&Z, and City Council Meeting #1"
and "#2") and 276855 ("Joint P&Z and City Council Meeting #1"). A row also needs the stable UID
(`_uid` hashes author, body, meeting date and same-day sequence, so the date is required), the exact
provider title text as captured in the record for `quote_hash` (`provider_title` alone suffices), and
the feed slugs as `body_id`s (`addison-tx-city-council`, `addison-tx-planning-and-zoning-commission`,
`addison-tx-community-partnership-committee`). The records live in state storage, not the repo, so a
maintainer-side lookup of those three records is the next data step; then each row is one reviewed
append to `config/joint-participants/<source_key>.jsonl`.

## 10. PR-sized implementation steps

1. **Validator + schema** (implemented, inert) — `citypods/joint_participants.py`, loader, tests
   (§6.6), empty ledger dir. No search change. The D3 selector lint (below) is a separate later
   follow-up.
2. **Search document fields** — `participants`/`official_label`, schema 3→4, cache 4→5, hash inputs,
   manifest `bodies`/`body_coverage`; tests §6.1–6.2, 6.7, 6.8; shard-size report in PR body.
3. **Seed ledger rows** — Council/P&Z and Council/P&Z/CPAC proven examples with evidence (data only).
4. **Client filter/browse/dedup** — facet by participant, once-per-UID counts, cross-shard merge;
   tests §6.3–6.5 (lands with the R8 UI work).
5. **Presentation + a11y** — participant line, label retention, announcements (R8 UI).
6. **CLI proposal helper** (optional) and docs: ARCHITECTURE Search row, review/11 → Shipped.

## 11. Maintainer decisions (resolved 2026-11-29 on GH#2018)

- **D1.** Ledger lives in the repo: `config/joint-participants/<source_key>.jsonl`.
- **D2.** Evidence allow-list accepted; `provider_title` alone is sufficient proof for `proven`.
- **D3.** Feed selectors are validated against the ledger by a lint, a separate later follow-up
  (maintainer ruling on the issue, superseding the earlier "inside the implementation" record).
  The lint reports disagreement (a proven participant whose feed does not include the UID, or the
  reverse); it never changes feed behaviour.
- **D4.** Bundled separate proceedings stay single-body here and are handled by segmentation.
- **D5.** Participants are used for **filtering only**, and additively: a document matches a body
  filter if the participant ledger *or* any other existing match path (label, selector, text fields)
  matches. Participant data may add matches; it must never remove a candidate that matches on other
  fields, so incomplete or inaccurate participant labels cannot hide a meeting. The participant
  label is not a ranking signal. (This supersedes the §3 "Text search" bullet, which no longer adds
  participant labels to the relevance-ranked `body` field.)
