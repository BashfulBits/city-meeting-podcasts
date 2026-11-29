# 64 — Sourced resource links mentioned in meetings (AI-extracted, verified)

Status: **L2 — design contract (this PR); no code, config, lane or production change.** Tracks
[GH#2250](https://github.com/BashfulBits/city-meeting-podcasts/issues/2250). Decides issue
Step 1 (extraction venue) and specifies Steps 2–5 end to end. Numbering note: 63 is taken by an open
branch (joint meetings); renumber at merge if another doc lands first.

## 1. Goal and non-negotiables

Speakers cite outside material ("Section 211.006", "Resolution 24-102", "the parking study"). Show
notes could link those, but only when each link is (a) grounded in a verbatim transcript quote,
(b) resolved by **code, not by the model**, and (c) verified live. Invariants (SECURITY.md "LLM output
is untrusted"; AGENTS.md):

1. AI-extracted links **never** enter `ep.links`, `episode_resource_links()`, or `official_links`
   (`site.py:330`). They have their own field, render function and heading.
2. The model never emits a URL. A URL exists only if a resolver in §5 produced it from a closed set.
3. Every fetch goes through `validate_source_url` (https only, public IPs, per-resolver host allowlist).
4. Default off; no production lane or config change until the flag in §11 is flipped by the maintainer.

## 2. Step 1 decision: extraction venue

### 2.1 What the code actually says (issue premises that are stale)

- **There is no summarization lane.** `llm_lanes` in `config/site_config.yml` has no summary purpose;
  `ep.summary` is copied from provider records (`records.py:2374`) and the "show-notes lane" in the
  issue does not exist. Option B is therefore "build a new lane", i.e. a variant of C with extra scope.
- **`r6-moments` is not council-only.** `rollout_meeting_families: [council, planning_and_zoning]`
  (`site_config.yml:427`); 8 council + 7 P&Z feed configs. The stage skips other families as
  `policy_held` (`stages.py:1216`).
- **Moments already ships the whole transcript** (`transcript_text` + up to 80,000 chars of agenda,
  `stages.py:1296-1320`); input is routed by size at `MOMENT_SIZE_THRESHOLD_TOKENS = 45_000`.

### 2.2 Measured cost (offline; no provider calls)

Sources: code above, `config/site_config.yml`, `evals/chapter-agenda/manifest.json` (29 agendas),
`evals/open-weight-decision/manifest.json` (60 moment passages, 36,156 tokens at chars/4), and
production counts already committed in review/58 and `review/evidence/2026-11-11-*`.

| Quantity | Value | Source |
|---|---|---|
| Moments ingress cost per job | 5 write units (3 base + 2 indexed models) | `site_config.yml:239` |
| Moments eligible / throughput | 145 eligible, 4,218 blocked on transcripts; ~9 jobs/day | review/58 §4, §12 |
| Judge fan-out per re-extraction | ~5 quotes × 3 judges = 15 jobs per meeting | `evidence/2026-10-02-llm-800-meeting-capacity.md` |
| Moments output budget | 36,864 tokens, `route_max`; reasoning-heavy routes use 21k–58k | `moments.py:152`, evidence 2026-11-11 |
| Agenda text, tokens | p50 583, max 11,914 | chapter-agenda manifest (29 eps) |
| Mention density, 60 sampled passages (~600 tok each) | statute cite 1, numbered resolution/ordinance 0, newspaper/portal/social words 2 | regex over open-weight-decision manifest |
| Statute strings in the 29 agendas | dominated by Open Meetings Act §551.07x (closed-session authority) | regex over the same manifest |

The density sample is small and is a *prior*, not a result: resolvable mentions are **rare** (a few
percent of passages), and the one statute family that appears constantly (§551.07x) is closed-session
boilerplate that §5 must not link.

| | A. bundle in r6-moments | B. bundle in summarization | C. new two-stage lane (issue) | **D. deterministic-first + windowed lane (chosen)** |
|---|---|---|---|---|
| Exists today | yes | **no lane** | no | no |
| Recipe invalidation | `MOMENTS_PROMPT_VERSION`/contract change is in `recipe_hash` ⇒ **every** council + P&Z episode with a recipe re-queues: ~145 eligible × (1 + 15 judge jobs) ≈ 2,300 jobs ≈ 16 days of moments throughput, and a new prompt version opens a new calibration cell (moments.py:24 comment, review/36) | n/a | none (own recipe) | none (own recipe hash, own state) |
| Extra dispatch jobs | 0 | 1 per meeting | 1 per meeting (full transcript again) | **0 for meetings with no candidate window; ≤1 otherwise** |
| Extra input tokens | 0 (but longer prompt) | full transcript | full transcript (≈ doubles moments input) | candidate windows only (~600 tok each, ≤12) ≈ <10% of C |
| Ingress units | 0 | 5/job | 5/job | 5/job only when a window exists |
| Failure coupling | strict schema: a bad `referenced_resources` fails the whole moments reply; shares the 36,864 output budget | n/a | isolated | isolated |
| Quality gate | none new; moments has no eval set (review/11 #1852 gap 2) | no discrete label | own eval | own eval |
| Scope | council + P&Z (inherited) | n/a | any | own list, council first |

**Decision: D.** A is rejected on measured blast radius and coupling to a lane that has no eval set.
B is rejected because the lane does not exist. C is right on "model never emits URLs" but wastes a full
transcript pass per meeting to find a few-percent signal. D keeps C's two-stage contract and adds a
free **Tier 0**: regex/agenda matching over the transcript finds candidate windows and resolves
statute/resolution/agenda-packet mentions with **no LLM at all**. The LLM lane (Tier 1) only sees
the leftover windows (news, studies, portals, vague plan names) and only returns mentions. Tier 0 can
ship, be evaluated and be useful before any lane is registered.

## 3. Pipeline

```
transcript segments ──► Tier 0 candidate windows (regex cues + agenda-packet title match)
                              │                     │
                   deterministic mentions     leftover windows (≤12, ±3 segments)
                              │                     ▼
                              │            Tier 1  r6-resources LLM lane (default off)
                              │            returns ResourceMention only (no URLs)
                              ▼                     ▼
                        ground_mention(): quote must be verbatim in the window
                                   ▼
                         resolve(): closed resolver set (§5)  ──► unresolved ⇒ ledger only
                                   ▼
                         verify(): validate_source_url + HTTP 200 + content check (§6)
                                   ▼
                       privacy filter (§8) ──► admitted rows ──► render (§7)
```

New stage `resources` (feed-only, runs **after** `moments`, before `FeedStage` output; it does not
affect audio bytes, so no `AudioStage` ordering concern). It is `stop()`-gated around network and
LLM work only; reading the ledger is cheap bookkeeping and never gated (AGENTS.md "deferred ≠ failed").

## 4. Mention contract (Step 2)

LLM output is untrusted and **never contains a URL field** (`extra="forbid"` rejects one).

```python
RESOURCES_CONTRACT = "resource-mentions"   # new, own response model; not MOMENTS_CONTRACT

class ResourceMention(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=2, max_length=200)
    category: Literal["statute_or_code", "city_document", "study_or_report",
                      "news_article", "portal", "other"]
    quote: str = Field(min_length=3, max_length=400)      # verbatim transcript text
    window_id: str = Field(min_length=1, max_length=64)   # which supplied window
    identifier: str | None = Field(default=None, max_length=80)  # "211.006", "24-102"
    # no confidence field: it is uncalibrated, never used for admission (review/35 §8)

class ResourceMentionResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mentions: list[ResourceMention] = Field(default_factory=list, max_length=12)
```

This drops the issue's `search_query` and `confidence`: no safe-search resolver is in v1 (§5), so a
query has nothing to feed, and an uncalibrated confidence invites misuse.

**Grounding (hard gate, deterministic, applies to Tier 0 and Tier 1 alike).** A mention survives only if
`transcript_region(quote, window_segments)` returns a region (`moments.py:212`: whitespace/casefold
normalized exact substring over timed segments, end > start). The returned `(start, end)` becomes the
mention's `t_start` (served time, `basis: served`, same convention as moments). Any other result drops
the mention and increments `ungrounded_dropped` in the ledger. For Tier 1, `identifier`, when present,
must also appear as a substring of the quote after the same normalization; otherwise it is nulled
(the mention can still resolve by title only against the agenda packet). Note `_contains_text` is
referenced by the issue but the shipped primitive is `transcript_region`; implementation PR 1 must
confirm the name still matches before importing (stop-and-ask rule, AGENTS.md).

Prompt-injection posture: transcript text is data; the window JSON is the only user content; response
is schema-validated; a reply naming an unknown `window_id` is dropped.

## 5. Resolvers (Step 3)

A resolver is a pure function `(mention, episode_context) -> Candidate | None` registered in a closed
table (`RESOURCE_RESOLVERS`), each declaring its **host allowlist**. A URL not produced by a resolver
cannot exist.

| Resolver | Matches | Produces | Allowlist |
|---|---|---|---|
| `agenda_packet` | title/identifier fuzzy-matches an attachment name in `ep.agenda_backup` / provider agenda documents (token-set ratio ≥ 0.85 **and** identifier equal when present) | the provider's own document URL | the provider hosts already allowed for that feed |
| `tx_statute` | `(Local Government|Transportation|Property|Government|Tax|Water|Utilities) Code (§|Section)? N.N+` | `statutes.capitol.texas.gov` deep link for that code | `statutes.capitol.texas.gov` |
| `municipal_code` | "Section N-N of the (city|town) code", "UDC §…" for cities with `municipal_code_url` in config | host-specific pattern for Municode / American Legal | the configured code host only |
| `numbered_instrument` | `Resolution|Ordinance (No.)? N-N` that equals an attachment/title in the agenda packet | that attachment URL | as `agenda_packet` |

Rules: (1) **Denylist** the Open Meetings Act closed-session sections (Gov't Code §551.071–.089) and
other procedural boilerplate: they appear in nearly every agenda and add noise, not value. (2) No web
search resolver in v1: it re-introduces the hallucination surface the issue is trying to remove.
`news_article`, `portal` and `other` mentions are **recorded in the ledger but never rendered** until a
later, separately evaluated resolver exists. (3) Ambiguity (two packet matches within 0.05) ⇒ no link.
(4) New cities get municipal-code resolution only by adding config, never by code.

## 6. Verification gates

For each candidate URL, in order; any failure ⇒ ledger row with a `reject_reason`, not rendered:

1. `validate_source_url(url, allowed_hosts=resolver.allowlist, resolve=True)`.
2. `GET` through `citypods/http.py` (retry/backoff, timeout, response-size cap, bounded redirects);
   **every redirect hop re-runs `validate_source_url`** and the final host must remain in the allowlist.
3. Final status exactly 200; content-type `text/html` or `application/pdf`.
4. **Content check against soft-404s**: for `tx_statute`/`municipal_code`, the body must contain the
   cited section number; for packet documents, a size > 0 and a PDF magic number. A 200 that lacks the
   identifier is rejected (statute sites return 200 for missing sections).
5. Stamp `verified_at` (ISO-8601) and the final URL.

Dead links: re-verify rows older than 30 days at most once per run within the `stop()` budget. One
failure ⇒ `status: recheck`, still rendered; a second consecutive failure ⇒ `status: dead`, hidden from
render but **kept** in the ledger (append-only; never delete). Network/timeouts are *deferred*, not
failed: they do not count toward `dead`. Rendering reads only `status: ok|recheck`.

## 7. Presentation (Step 4)

Pure function `episode_resource_mentions_html(ep)` in `feeds.py`, called from `episode_notes_html()`
**after** the official `Resources:` list and the pull-quote line. Never touches `pairs`.

```html
<p><strong>Referenced in this meeting (AI-extracted; links checked automatically):</strong></p>
<ul><li><a href="URL" rel="nofollow noopener">Texas Local Government Code § 211.006</a>
    — mentioned at 1:23:45</li></ul>
```

- Escape every field; URL via the existing `escape`; CDATA terminator handling is inherited.
- Cap at 8 rows; order by `t_start`; label text is the **resolver's canonical label**, not the model's
  `title` (the model never controls link text for statutes).
- The early-return in `episode_notes_html` must account for the new field so a feed with only AI rows
  still renders the section, and a feed with none stays byte-identical to today.
- The permalink page (`site.py`) gets the same function's output in a separate block below "Official
  links"; the "mentioned at" time links to the existing served-time anchor. No new JS.
- `ARCHITECTURE.md` gains one row when the render ships.

## 8. Privacy of public commenters

Layered, structural first:

1. **Allowlist-only URLs** (§5): a personal site, social profile or address cannot resolve, because no
   resolver can produce it. This is the main control.
2. **Category fence**: only `statute_or_code` and `city_document` render in v1.
3. **Window fence** (Tier 0): drop windows whose segments include speaker-name introductions of members
   of the public when diarization marks the speaker as a commenter (review/31 identity gate); where
   speaker labels are absent, rely on 1–2.
4. **Quote screen**: reject any mention whose quote matches street-address, phone, email, handle (`@x`),
   or social-domain patterns; the prompt repeats the `MOMENTS_SYSTEM_PROMPT` rule (no personal sites,
   social accounts or addresses; never name a member of the public).
5. The rendered row shows the *resource*, never the quote or a speaker name.

## 9. Storage

Chosen split, by size and merge semantics (`records.merge_persisted` append-only):

- **Sidecar** `resources/<recipe_hash>.json` in content-addressed storage: the full ledger (every
  mention, grounding result, resolver, reject reason, verify history, `ungrounded_dropped`). Large and
  diagnostic; never read by feed render.
- **Episode fields** (small, render-ready): `resource_links_verified: list[dict]` (admitted rows only,
  ≤8, ~250 B each) and `resources_recipe_hash: str | None`. This keeps `episode_notes_html(ep)` a pure
  function of `ep`, matching how `moment_pullquote_candidates` is rendered today.
- Recipe hash = pipeline version, Tier 0 rule version, prompt version (Tier 1), model tuple, transcript
  key, agenda key, resolver table version, `episode.language`. Its inputs are disjoint from
  `moments_llm_recipe_hash`, so neither can invalidate the other.
- **Pipeline-version backfill story (AGENTS.md):** initial introduction is a new field with no prior
  value, so nothing is invalidated. Later Tier 0 rule changes bump `RESOURCES_PIPELINE_VERSION` and
  **auto-invalidate gradually** at no LLM cost (Tier 0 is deterministic); Tier 1 prompt bumps invalidate
  only episodes that had leftover windows. Each such PR must state this.

## 10. Evaluation (review/48, #1852 conventions)

`evals/resource-links/` mirrors `evals/chapter-agenda/`:

```
evals/resource-links/
  README.md          provenance, selection rule, known limits, admission rule
  manifest.json      frozen inputs only: transcript windows + agenda text + packet attachment names
  gold.json          human labels: mention? category, identifier, correct target URL or "none"
  holdout/           meeting-disjoint split; nobody inspects outputs while tuning
  results/<date>.json
scripts/eval_resource_links.py   --split main|holdout, --rescore, --freeze (bumps version)
```

- **Gold is human-labeled**, not model-labeled (the `r6-moments` set is 34/60 model-labeled and 58/60
  one-sided, #1852 gap 2). Selection: ≥40 meetings main + ≥20 holdout, council + P&Z, stratified by
  provider and length, including ≥10 meetings with **no** resolvable mention (negatives matter).
  Candidate meetings are chosen by Tier 0 hit/miss so the set is not all positives; this is recorded.
- Ledger keys `eval_dir` in `evals/coverage.yml` (`r6-resources: eval_dir: evals/resource-links`);
  `tests/test_eval_coverage.py` fails a lane with neither a set nor a dated exemption, so the lane PR
  cannot land before the set.
- **Metrics:** `valid_rate` (schema-valid after ≤1 retry), `grounded_rate`, `link_precision` (rendered
  link equals human target), `link_recall` over gold-resolvable mentions, `reject_correctness` (dead /
  wrong / private URLs rejected), `privacy_leaks` (rendered rows that fail the §8 screens).
- **Pass bar (proposed; maintainer sets it at PR 2):**
  - `privacy_leaks == 0` and `wrong-target rendered links == 0` on **both** main and holdout (omission
    is harmless; a wrong link is not).
  - `link_precision ≥ 0.98` over rendered links; a Tier 1 model must also have `valid_rate ≥ 0.95` per
    chapter-agenda convention and `grounded_rate ≥ 0.9`, and more than 10% unanswered ⇒ inconclusive.
  - **Recall bar is deliberately low** (`≥ 0.5` of gold-resolvable statute/packet mentions for Tier 0)
    because missing a link costs nothing; it exists to prove the feature is not inert.
  - A Tier 1 candidate beats the Tier 0-only baseline only if precision is not lower on both splits and
    it adds recall; otherwise Tier 1 is not worth a lane and §11 stops after PR 6.
- **Unit tests (Step 5, no network):** fabricated quote ⇒ dropped; URL-bearing model field ⇒ schema
  reject; private IP / http / off-allowlist redirect ⇒ rejected; soft-404 200 ⇒ rejected; official
  links byte-identical with and without AI rows; `episode_resource_links` never contains an AI row
  (structural test over the render path).

## 11. Rollout: small PRs, default off

Flag: `resource_links: {enabled: false, rollout_meeting_families: [council]}` (new top-level block,
same shape as `moment_evaluation`). Nothing runs, renders or dispatches while `enabled` is false.

| PR | Scope | Production effect |
|---|---|---|
| 1 | `citypods/resources.py`: models, `ground_mention`, Tier 0 window finder, resolvers, §8 screens; pure functions + unit tests | none (unused) |
| 2 | `evals/resource-links/` set + `scripts/eval_resource_links.py` + README, human gold, holdout; fix the bar | none |
| 3 | Verification gate (`verify()`) with injected fetcher/resolver; offline tests | none |
| 4 | Episode fields + sidecar + `ResourcesStage` (Tier 0 only), flag-gated, shadow: writes ledger, renders nothing | none while disabled |
| 5 | `episode_resource_mentions_html` in feeds + permalink block; tests incl. byte-identical-when-empty; ARCHITECTURE row | none while disabled |
| 6 | Maintainer enables Tier 0 for council (config change, own PR) after eval passes | council feeds only |
| 7 | *Only if §10 says Tier 1 earns it:* register `r6-resources` in `llm_lanes` (units/reservation ratio per review/58), `INGRESS_PURPOSE_RESERVATIONS`, `evals/coverage.yml`, response contract, shadow run | new lane, default off |
| 8 | Re-verify/dead-link sweep, P&Z expansion | per eval |

Each PR carries a `changelog.d/` fragment and updates review/11 (+ ARCHITECTURE when behaviour lands).

## 12. Decisions needed from the maintainer

1. **Venue D** (deterministic-first, own lane later) instead of the issue's A/B/C.
2. **v1 renders only `statute_or_code` and `city_document`**; news/portal/study mentions stay in the
   ledger until a resolver for them is designed (no web-search resolver).
3. Scope: **council first** (issue says council-only; moments is actually council + P&Z).
4. Storage split in §9 (verified rows on the episode, ledger in a sidecar).
5. The pass bar in §10, in particular zero tolerance for wrong links and a low recall bar.
6. Whether Tier 1 (a paid-in-quota LLM lane) is built at all, decided after PR 2's measured Tier 0
   recall rather than before.

## 13. Risks and limits of this design

- The density sample is 60 passages from a moments-quality set, not whole transcripts; real hit rates
  are unmeasured until PR 2. If Tier 0 recall is near zero the feature should stop, cheaply.
- Statute sites change URL schemes; resolvers carry a version and a content check precisely so a
  scheme change fails closed (rows rejected), never silently wrong.
- Provider agenda-document URLs can rot; the 30-day re-verify handles it, at the cost of a bounded
  number of GETs per run.
