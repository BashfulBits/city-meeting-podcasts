# Technical Design Roadmap (canonical, living)

**Status: LIVING · last updated 2026-12-22 (streamed long replies design, review/75; FLAME 64 kbps chaptered-MP3 rollover shipped, review/62 §15; moments split GH#3272 amendments, review/68; judged
summary and decision candidate tasks in shadow, review/71; earlier: status reconciliation R5/R6/R7
merged, review/57 cutover run, review/39 shipped, R3 OCR hardening closed; earlier: publication-selection machinery under review;
Initiative 20 shipped in PRs #1617–#1622 — LLM
endpoint rate-limit characterization & failure-class-aware backoff; review/45 reconciled against
`main` after 123 commits; interactive direct remedy #1231; Gemini free-tier hard input ceiling +
`/remedy` deferral fix, §Rate-limited LLM dispatch Worker)**

Maintainer-directed R10 row-efficiency follow-up (started 2026-10-28; updated 2026-10-30):
[review/57](57-llm-dispatch-row-efficiency.md) is **implemented and dormant**: compact model-set
queue, packed provider/route/estimate/lease ledgers on the scheduler row, route-sharded usage and
failure telemetry, immediate recovery with persisted recovery statistics, and a guarded
`POST /v2/packed-state` cutover and rollback that runs in one transaction under a drained global
pause. Three 80-tick real-coordinator replays (15 bundles, 90 in-flight calls, completions delayed
to 720 s, abandoned bundles, a restart, every failure class) averaged 30.6-31.3 writes per cron
against 69-72 for legacy with identical selections and audited state; reads rose 12-22%. The
maintainer prioritized average and total writes over a hard per-cron cap. No quota change and no
change to Phase R's sequence. Production cutover is an operator step per the review/57 runbook.

Maintainer-directed Google quota recovery (2026-10-19, shipped in PR #2507):
[review/55](55-adaptive-input-token-admission.md), quota recovery follow-up,
records the approved TPM retry-deadline, HTTP 429 size-recovery, and lease-held/completion-settled
input-window fixes. The 15-second jitter explanation remains a hypothesis; the maintainer verified
the two Google keys belong to separate projects. No provider quota or artifact version is changed.

Maintainer-directed follow-up: [review/56](56-gemma-aistudio-acceptance-plan.md) is **L2**.
It records post-deploy refusals and the goal of roughly 95% AI Studio packet coverage, with
larger same-model routes serving size overflow. Diagnostics, complete-request packing, route
acceptance feedback, and bounded recovery have explicit rollout gates; tuning is not deployed.
The first diagnostic slice **shipped in PR #2509** (October 19 Central) and logs quota facts and
correlated attempts without changing packing or quota behavior. The passive report **shipped in
PR #2510**; [initial baseline](evidence/2026-10-19-gemma-2509-baseline.md) confirms the
16k per-minute quota dimension but has insufficient mature/new-producer samples for a rate claim.
The follow-up bounded-recovery slice **shipped in PR #2511**:
Google TPM refusals exclude the refusing project for that packet, preserve the transient retry
allowance, and permit remaining same-model routes without learning an unproven size bound.
Response-timeout recovery shipped in PR #2512 and moves work to fitting siblings after two
confirmed deadlines per route. The L3 sizing slice **shipped in PR #2513** (2026-10-20): it sizes complete chat requests and uses correlated
Google refusals followed by NVIDIA combined input/output usage above 16k for downward packing
feedback (maintainer-authorized empirical rule, not a claim about Google's quota dimension);
[overflow evidence][overflow-timeouts]
records NVIDIA failures after successful route recovery. Request tuning remains unpromoted.

Maintainer-directed Gateway retry follow-up (2026-10-21): explicit single-attempt handling for
both Google Gemma-31B project routes is in PR review. Worker-owned paced recovery remains intact;
[three-arm replay evidence](evidence/2026-10-21-gemma-gateway-retries.md) records the result and
limitations. This does not establish the 95% producer coverage goal.

[overflow-timeouts]: evidence/2026-10-20-gemma-overflow-timeouts.md

Maintainer-approved judge prerequisite (2026-10-20, implementation under validation):
[review/53](53-judge-stack-tags-and-moments.md#typed-chat-reply-validation-maintainer-approved-prerequisite-2026-10-20)
requires per-kind chat replies and direct frozen-packet validation across active/bench free routes
before PR7. Legacy judgments remain untouched; recovery and graduation still require their gates.

This is the canonical **forward design** reference for the project — the single map of every initiative
needed to deliver [ROADMAP.md](../ROADMAP.md) and [VISION.md](../VISION.md), the maturity of each, and a
pointer to its detailed design. It exists to:

- be the place a developer or AI agent goes to **pick the next thing to build** with full understanding;
- **seed GitHub Issues** (a development-ready entry contains enough to file issues with no further design);
- keep the project's design documentation from **going stale** (the failure mode of `review/00–10`).

Unlike `review/00–10` (point-in-time snapshots), **this document is kept current**. Its companions:
[ARCHITECTURE.md](../ARCHITECTURE.md) (as-built), [CHANGELOG.md](../CHANGELOG.md) (what shipped),
[CONTRIBUTING.md](../CONTRIBUTING.md) (process — the *normative* copy of the lifecycle below).

This roadmap also folds in and supersedes the standing parts of the **Codex review**
([`review/10`](10-codex-architecture-throughput-roadmap-review.md)); see §8 for the appraisal and the
post-review code queue.

PR #2508 (under review) moves producer caps to Worker daily and per-purpose queue admission.
Its review fixes use a queued-only purpose index with conservative row-write reservations,
preserve backlog policy within moments families, and count results by feed view. No artifact
version or backfill identity changes are introduced by these fixes.

---

## §1. How to use this document

1. Find an initiative in the **current phase** (Phase H first) whose **maturity is L3**.
2. Open its **breakout doc** (`review/12+`) and implement from the file/test/sequencing plan there.
3. Update the docs per the **lifecycle contract (§2)** in the same change — including flipping this
   document's catalog entry and adding a [CHANGELOG.md](../CHANGELOG.md) line.
4. When a planned development step is completed (especially once its PR merges), do the **Implemented**
   row in §2 immediately: mark it Shipped here with the PR link, add the CHANGELOG entry, stamp/freeze
   its breakout, move/narrow the ROADMAP item, and update ARCHITECTURE if the shipped code changed the
   as-built system shape.
5. Before committing an edit to *this* file, run the **standing verification checklist (§7)**.

---

## §2. Feature lifecycle & doc-update contract

The normative copy lives in [CONTRIBUTING.md](../CONTRIBUTING.md); this is the mirror. Every feature
travels this pipeline; when you move it forward, update the listed docs **in the same change**:

| Stage | Trigger | Update (change X → update Y) |
|---|---|---|
| **Idea (L0)** | captured | `VISION.md` (long-horizon) **or** this doc's Deferred-backlog (§6) |
| **Committed (L0→L1)** | promoted to near-term | `ROADMAP.md` + catalog (§4) at L1 + write the L1 sketch inline (§5) |
| **Designed (L1→L2)** | approach chosen / next-up | **break out** to a new `review/NN`; catalog entry → L2 + link |
| **Dev-ready (L2→L3)** | full design done | mature `review/NN` to L3; **cut GitHub Issue(s)**; catalog → L3 |
| **Implemented** | PR merged | catalog → **Shipped** (+PR link); add **CHANGELOG.md** entry; update **ARCHITECTURE.md** if architecture changed; **freeze + stamp** the breakout ("Implemented in PR #N"); move ROADMAP item to "Recently shipped"; close/narrow issues; capture any durable decision in the relevant committed doc |
| **Superseded** | abandoned/replaced | mark the catalog entry; note in CHANGELOG if ever partially shipped |

---

## §3. Maturity ladder (and where each level lives)

| Level | Meaning | Lives in | Promote when |
|---|---|---|---|
| **L0 Idea** | named only | `VISION.md` / `ROADMAP.md` (+ catalog row) | an approach is worth sketching |
| **L1 Sketch** | problem + 1–3 candidate approaches, rough tradeoffs | **inline in this doc (§5)** | an approach is chosen / it's next-up |
| **L2 Designed** | chosen approach; data-model deltas; module/file plan; interfaces; risks | **breakout `review/NN`** | the design is detailed enough to estimate |
| **L3 Dev-ready** | full 08/09 depth: concrete file/function changes, test plan, sequencing/DAG, migration/backfill, acceptance criteria | the **same breakout**, matured | ready to cut into Issues & build |

**Break out at L1→L2.** A breakout doc is born when an initiative is committed to an approach and is
about to be worked next (or when its design exceeds ~one screen). Until then it stays an L1 sketch here.

---

## §4. Initiative catalog (exhaustive)

Every feature named anywhere in the project's docs (review/01 #1–#57, review/02–09, ROADMAP, PLAN, and
open issues) appears here, in a phase or the Deferred backlog (§6). `#NN` = review/01 roadmap item;
`GH#` = GitHub issue.

GitHub development issues are cut just-in-time only for remaining Phase-H work. Auto-managed health
signals and individual city requests may remain open as operational inputs; later-phase initiatives
live here until their series becomes active.

### Maintainer-directed feed taxonomy simplification (2026-10-02)

Aggregate-only TIF subscriptions for Dallas and Fort Worth and the remedy guard shipped in
PRs [#1973](https://github.com/BashfulBits/city-meeting-podcasts/pull/1973) and
[#1974](https://github.com/BashfulBits/city-meeting-podcasts/pull/1974).
[Coverage and migration evidence](tif-coverage-2026-10.md) records their archive checks.
The [historical inventory](historical-feed-coverage-2026-10.md) merged in #1975; directions A–F
are approved but residual policy application is still P0, not completed by merging that inventory.
The 2026-10-06 current-selector replay linked all 680 inventory labels to cached UID-level selector
results: 14 labels are fully matched, one is partial and 665 still have no selector match. Only 20
of 2,028 cached UID/label associations link to the 169-case register. The detailed crosswalk and
input hashes are recorded in [the refreshed replay](evidence/historical-selector-replay-2026-10-06.csv)
and its manifest. Cached sources date to October 3; this is not live-source completeness or
ownership proof. P0 remains open until each inventory row receives an evidence-backed disposition
and required source refresh/deployment checks.

After the frozen replay, read-only public checks verified the approved Archive-only projection for
six exact Addison UID/GUID pairs in
[`addison-archive-live-2026-10-06.json`](evidence/addison-archive-live-2026-10-06.json): all ten
current Addison RSS feeds and both Town Meetings browse pages omit them; all six direct raw pages
remain available. Citizen Advisory remains in the Town Meetings feed and browse pages. The two
public search routes returned 404, so live search omission was not independently observed. These
six publication-disposition cases are resolved without claiming their historical content or
institution is identified; their individual missing-evidence notes remain. On 2026-10-07, the
maintainer also accepted the single Citizen Advisory compilation in Public Input as its P0
classification. Its exact historical program-to-recording link remains unknown, but is no longer a
blocking classification question; the archive's 11-item count does not establish a missing part.
The register now has 162 resolved and seven open cases. The 680-row P0 baseline remains open until the
remaining source-binding evidence cases are resolved or otherwise dispositioned.

Maintainer clarification (2026-10-04): specific continuing standing committees, including Council
subcommittees, have dedicated feeds across cities unless evidence establishes a temporary body.
Seasonal schedules and Council-only membership do not make a committee temporary. Addison CPC's
[dedicated-feed contract](51-unexpected-body-remedy-flow.md#addison-cpc-dedicated-feed--l3-implementation-under-validation)
shipped in PRs #2003/#2010; it supersedes Council placement, preserves source identities and records
historical meeting/recording gaps in its dated evidence packet.

The approved joint-meeting rule applies across all cities and future onboarding: publish the same
recording in each officially proven participating body's feed, preserving stable identity. This
requires genuine joint convening, not topic mentions, common membership or bundled separate meetings.

Classification settlement hold (2026-10-04) was explicitly lifted by the maintainer at 19:50 UTC
that day; it is not an active review restriction. See the
[retained-label audit and proposed policy](evidence/addison-body-policy-audit-2026-10-04.md).
Prepared CPC coverage alone does not complete this city baseline or authorize broader migrations.
The approved public-input/briefing and BZA presentation slice is L3 in
[review/51](51-unexpected-body-remedy-flow.md#addison-public-input-display-and-verified-routing--l3-bounded-implementation),
tracked by #2009 and implemented with validation passed; review disposition is in PR #2010.
Citizen Advisory remains public input with stable identity. The maintainer accepted its P0
classification on 2026-10-07; the exact historical program-to-recording link remains unknown in the
evidence record, and no missing recording part is inferred. Unknown older recordings are not
silently retired.


### P0 historical coverage rules — deployed baseline (2026-10-07)

After PR #2106, the maintainer approved one Public Info feed per city for briefings,
information and public-input sessions; a separate Fort Worth Speaker’s Podium feed; a Dallas bond
program feed; new named-body feeds at the five-distinct-UID cutoff (with the previously approved
Denton Bond Oversight exception); and reusable additions to existing feeds. Ordinary cancellations
and entries without usable recordings stay with the existing no-recording flow.

The final decision worksheet covers all **680 historical title patterns / 2,028 source-and-UID
listings**. After PR #2154, 518 patterns (1,667 listings) are assigned by local feed rules, one
pattern/listing is archive-only, and 161 patterns (360 listings) are not to pursue. The corrected
local replay of 26,555 cached source records reports 1,975 added policy placements across 1,952
source/UID pairs, and 30 removed Fort Worth City Council placements for the “Minority Leaders and
Citizens Council” civic series. Ten Dallas CBTF selections already appear in live Bond Program RSS.
The maintainer directed that GUID 272574 remain only in Dallas Bond Program. The full 5,353-record
Dallas replay found exactly one Public Info placement removed and no other Dallas feed changes. The
catalog-wide added-placement count is 1,975, with 1,952 distinct source/UID pairs, 30 removed
placements, and a net increase of 1,945 feed assignments. The unmatched count stays 411: 405
intentionally not pursued and six approved Addison archive-only items. The six are absent from
regular feeds and browse pages, and their individual archive pages remain available; only search
visibility is unverified because the public search index is unavailable. The October 3 Dallas
CBTF recording is verified in Bond Program only. The September 26 evidence case remains open until
the routing correction deploys and live RSS confirms Bond Program presence and Public Info and
Task Force absence. Public comment alone does not send a meeting to Public Info. The replay also
adds Dallas Subdivision Review Committee recordings to City Planning Commission and Denton Capital
Improvement Advisory Committee recordings to Planning and Zoning Commission. Full outputs are in
the [final replay report](evidence/p0-forward-rule-replay-2026-10-07.md).

PR #2112 merged the historical rules and PR #2111 added the approved Fort Worth publication notes.
Build and Deploy run #37643318454 passed rendering, feed validation, search processing and Pages
deployment. All 72 expected feed URLs
returned HTTP 200. Of the 1,965 proposed placements, 1,909 appear in public RSS. The remaining 56
have public meeting pages but no hosted audio player, so they are not materialized podcast episodes
and follow the normal no-audio path. This does not prove the city never had a source video.

For Fort Worth clip 3814, both UIDs retain their source records, chapters and audio. All four
Council/CCPD pages show the approved note, and the CCPD RSS contains both items. Council RSS holds
its newest 500 items beginning December 15, 2020, so it omits the July 24, 2020 recordings. The two related cases were closed after the maintainer accepted the permanent pages plus expected
RSS window behavior as sufficient P0 proof. The two #6334 assignments remain unchanged pending exact
segment evidence.

P0's historical baseline is verified complete on 2026-10-09; see the
[final report](evidence/p0-completion-2026-10-09.md). All 680 title patterns have recorded outcomes.
The refreshed 26,555-entry replay leaves 411 deliberately unassigned entries (405 not pursued,
six archive-only). Public browser search and archive-only filtering are verified; all four Dallas
#2171 recordings have identical UID/audio in all three approved feeds. Six evidence cases remain
explicitly carried open under the approved exit rule, not waived. P1 tooling shipped in #1987;
model admission and P2–P5 remain gated. Search-hosting cleanup is separately tracked in #2205.

For Dallas GUID 273327, the maintainer directed Bond Program only. A live RSS check found its
original UID/audio in Bond Program and absent from Public Info and the dedicated Task Force feed;
that case is resolved. Removing `CBTF` from the Bond Program audit exclusion aligns the P0 replay
with the existing `*CBTF*` selector, but is expected to change no published RSS. For GUID 272574,
the maintainer superseded the dual-feed decision and directed Bond Program only. PR #2164 removed
the Public Info assignment; the successful deployment after PR #2165 and live RSS checks confirm
the original UID/enclosure in Bond Program and absent from Public Info. That case is resolved. The
September 26 title remains out of Public Info; public comment alone does not qualify a meeting for
that feed. See the [post-merge P0 check](evidence/p0-post-merge-check-2026-10-08.md).


P0's [Addison UDC batch](addison-udc-coverage-2026-10.md) shipped in PR #1992, covering
three verified Unified Development Code Advisory Committee recordings. Exact labels exclude the
Open House; CPC duplicate identities shipped in #2003/#2010.

P0's [Pflugerville BOA batch](pflugerville-boa-coverage-2026-10.md) shipped in PR #1993, adding
the verified Board of Adjustment feed with ten retained recording identities, full source replay,
and fifteen regression cases.

P0's exact-label selector prerequisite separates bare committee names from distinct public-input
formats. It preserves the source namespace/UIDs and does not change any existing feed configuration.
The approved Fort Worth #3814 consecutive-proceedings note is L3 at
[review/51](51-unexpected-body-remedy-flow.md#consecutive-fort-worth3814-publication-note--l3-2107),
tracked by [#2107](https://github.com/BashfulBits/city-meeting-podcasts/issues/2107).

P0's [Arlington batch](arlington-coverage-2026-10.md) shipped in commit 5ffabb6, covering
the Housing Finance Corporation and Zoning Board of Adjustment with full provider/persisted replay
and retained UID verification. Reviewed Foundation duplicate groups shipped in #2002.

P0's guard prerequisite generalizes local policy protection to the approved aggregate families and
exact reviewed named bodies. Unknown identities remain held; this does not complete the historical
inventory or implement P2's persistent ledger.

[review/51](51-unexpected-body-remedy-flow.md), initially merged in #1976, records the P1–P5
structure and phase contracts. **P1 harness: Shipped** (#1987); physical route and effort evidence
is retained with the caveats below. P1 also has
a completed three-model, three-prompt, 60-recording comparison and an eight-case disagreement
diagnostic, preserved under `evals/remedy/results/`. On the original prompt, Sol + GLM Flash
agreed correctly on 52/60 with zero shared wrong agreements; these reused cases are comparison
evidence, not an independent benchmark of every physical provider identity. The maintainer
selected a bounded Sol + GLM Flash initial consensus followed by one DeepSeek V4.1 Flash + JEV
adjudication round, as specified in
review/51. The maintainer subsequently accepted the gathered P1 evidence for proceeding with the
P3 implementation. Observed GLM alias/serving-family and provider-default caveats remain recorded;
the production route configuration is unchanged, and JEV production dispatch remains gated.
The maintainer's feed-by-feed annotations for the eight diagnostic cases are stored separately from
the frozen gold. Publication-selection inactive machinery is **Shipped** in
[PR #1999](https://github.com/BashfulBits/city-meeting-podcasts/pull/1999)
([#1997](https://github.com/BashfulBits/city-meeting-podcasts/issues/1997)): strict proof schemas,
existing UID projection, pre-write holds and raw-page preservation. No city declarations are activated by that machinery PR. City activations and future-member admission stay L2
until exact winner/exposure/date proof and evaluated sticky-winner policies are ready.
#1986 historical activation is **Shipped** in [PR #2002](https://github.com/BashfulBits/city-meeting-podcasts/pull/2002);
#1989 remains held for artifact comparison and #1991 has approved July 9 winner/exposure and L3 activation under validation. Shared approved templates and cross-city cases are specified for one resolver/replay path in
onboarding and maintenance; verified identities and feedback remain city/source-scoped.
P2 deterministic policy/evidence/ledger work has met its P1 schema prerequisite; its exact scoped
L3 contracts and issues are being prepared. The maintainer approved source-partitioned immutable
feedback-event paths on 2026-10-04. P3 follows the consensus cascade now recorded in review/51,
and the maintainer accepted the gathered P1 evaluation evidence as sufficient to proceed with P3
implementation on 2026-10-14. This records an implementation-gate decision, not a runtime activation:
production route configuration remains unchanged. P3's pure consensus decision engine and manual
issue renderer are implemented in [PR #2444](https://github.com/BashfulBits/city-meeting-podcasts/pull/2444);
manual issues use binary include/exclude choices per feed, with deferral only at the finding level
through “hold for future evidence” and the existing P2 watch/blocked disposition.
The local replay tool and daily Worker caller/append-only observation log shipped in
[PR #2447](https://github.com/BashfulBits/city-meeting-podcasts/pull/2447), merged 2026-10-15.
The daily caller remains report-artifact-only and closed by shadow mode or missing exact
route/setting admissions. An admission may record `provider-default`, meaning no named reasoning
override; its hash covers the compiled route parameters and does not claim internal provider effort.
The maintainer accepted the existing `evals/remedy/` evidence for the P1
evaluation criterion; a second broad comparison and review/49's weekly league are not P3
prerequisites. PR #2449 merged on 2026-10-15, completing bounded GitHub proposal/issue publication
and the P2 human-disposition command: proposal candidates are revalidated before a human-review PR;
manual issues bind checked include/exclude choices to typed append-only P2 events. The evaluated
Sol, GLM Flash, and DeepSeek parameters are provider-default reasoning, 900-second request timeout,
950-second per-case deadline, and 16,384-token output cap; no temperature override was recorded.
These are documented in review/51. The admission schema now supports provider-default and hashes
the compiled route parameters. Exact serving identities and JEV's effective Worker parameters
still need verification and admission before activation. The route-selection record in review/51
also documents the P3 chat caller's runtime profile: the evaluated 16,384-token cap (aligned
2026-10-19) under the Worker's 720-second response ceiling, which the scored calls fit (slowest 162
seconds). Capture JEV Worker provenance before runtime admission. P3 implementation is
complete; operational completion is the authorized admission/configuration plus a monitored
end-to-end cycle. Production behavior stays fail-closed until then. P4–P5 stay
predecessor-gated until their evidence and issues exist. The 27 seed
cases are not admission evidence. Narrow alias-type qualification replaces the statistical gate;
partial historical coverage needs a documented exception; future cities default to separate TIF/PID
aggregates. Remedy/onboarding stay outside leagues. This is a maintainer-directed follow-up;
it does not silently reorder the unrelated Phase-H queue or change production route/Worker limits.

The maintainer selected a dedicated daily P3 Worker workflow on 2026-10-15 so the initial judge
round, disagreement adjudication, and report can complete across two or three daily invocations.
This does not change review/49's separate weekly judge-audit cadence. The caller resumes stable
Worker recipe hashes from the existing deferred-request registry and stores completed model votes
in the separate append-only P3 observation log; the P2 decision ledger remains for human
dispositions and may reference the resulting report. Reuse review/49's JEV adapter and pin
DeepSeek to `beatapi_deepseek_v4_1_flash_free`; JEV currently has only one catalog route. These are
design decisions, not an activated schedule or route change. The daily runner now persists ready
P3 reports for vanished findings and merges them back for publication, and cancels/removes stale
pending P3 jobs without touching active or in-flight work. Interactive remedy timeouts store a
durable recovery request; the hourly recovery workflow resumes one ready completed result rather
than resubmitting its evidence.

**P3 offline exercise (#2280, 2026-11-23).** A synthetic consensus now traverses the real
publication validator and planner, creates a proposal against a local bare Git repository and
fake GitHub, and verifies duplicate planning and missed-feedback reconciliation in an in-memory
ledger. The feed mutation and verification are stubbed. No provider, production GitHub or
production storage is contacted. This does not establish production behavior or model quality.

### Active reliability follow-up: interactive remedy (#1231)

Maintainer-directed, 2026-09-05; implementation in progress: direct-only, same-Actions-run remedy
classification, local per-finding schema/evidence correction, wildcard selectors for recurring
provider labels, compact complete-evidence batches, and an issue response
within a bounded job rather than a deferred Worker/sweep handoff. Preserve free-route quota accounting;
bypass legacy remedy result caches without deleting unrelated results or changing catalog versions.
Accepted edits must pass the full repository gate before a PR; incomplete classifications remain
explicit in the report. This narrows the existing interactive remedy contract, not the general
background-dispatch roadmap. See ARCHITECTURE's Unexpected-Body Remediation execution contract.

### Shipped (foundations) — see [CHANGELOG.md](../CHANGELOG.md)
INFRA-1..9 timeline foundation (GH#141) · #52 content permanence (absorbs **#45** self-healing
dead-enclosure re-resolve) · #51 official meetings link · #22
silence-trim · #21 loudness · #23 host-all · #122 concat · clips service · #1/#110 ASR · #11
`<podcast:transcript>` · #124 status dashboard/admin (#49 partial) · #29 SSRF gate · #35 projection ·
#36 run-history · #37 endpoint contracts · #38 retry/backoff · #43 alias validation · review/02 Change 8
provider capabilities · resource/agenda links + `content:encoded` + `<podcast:chapters>` · durable state
sync · #20 video enclosures (partial) · #26 video slide chapter images (review/61, GH#2707).

### Phase H — Hardening & Efficiency · breakout [`review/12`](12-hardening-and-efficiency.md)

> **Reprioritized 2026-06-08** (build-log root-cause analysis — see
> [review/12 § Build-log root-cause analysis](12-hardening-and-efficiency.md#build-log-root-cause-analysis-2026-06-08)):
> **H10 shipped in PR #232** and **H8 shipped in PR #235**; the remaining do-now reliability item
> **H11a** runs **ahead of H1–H5**. These fixes address what is actually turning Build & Deploy red on
> ~half of scheduled runs — runner
> starvation (unpinned ffmpeg `-threads` + no memory admission control; `continue-on-error` can't catch a
> runner-level SIGTERM/lost-comms). H10 fixed the broken ASR `align` path that yielded zero transcripts
> for caption-bearing feeds.

| Item | #/GH | Maturity | Status |
|---|---|---|---|
| H1 docs/issue reconciliation | #52-health, GH#110/#141/#154 | L3 | **Shipped** (this doc set + GH#154 closed, GH#110 narrowed to backfill/ops; GH#141 later closed when `review/11` became the sole cross-series backlog) |
| H2 projection wall-clock fix | R3 | L3 | **Shipped** (per_run_cap→None default; materialize_encoded calibration; hours_hosted bytes fallback; gate wait + peak load + window % telemetry in run_history.jsonl; complete logical-run aggregation for shard events; per-stage structured defer reasons; audio + transcript backlog ETAs in build_status) |
| H3 feed-validation publish gate | #53 | L3 | **Shipped** (`validate_build` + `citypods validate-build` CLI + `deploy.yml` gate before Pages upload; redirect feeds skipped; known-empty slugs demoted to warn) |
| H4 feed-health catch-up vs stalled states + per-provider error-rate tracking | R5 | L3 | **Shipped** (suppress catching-up; warn stalled ≥ 3/5; `provider_errors` in `run_history.jsonl` + `check_provider_error_rates`; `audit_feeds.py` auto-comments on state transitions; 19 new tests). **Extended:** `audit_feeds.py` now files one consolidated issue per *check* (not per `(slug, check)`) for every check except `meetings-url-dead`/`meetings-url-changed`, which stay one-issue-per-city since each needs a distinct human YAML fix. The title carries a live affected feed/city count; matching uses a hidden `key=` marker in the body (not the title) so the title can change every run without breaking reconciliation; per-feed "first seen" is tracked in a hidden JSON state block in the body itself (no external ledger); a visible comment posts only when the affected-feed *set* changes, not on a cosmetic "since Nd ago" refresh; bodies gained verbose causes/resolution guidance per check. **Extended 2026-12-03 (feed-health closeability, #2779/#2781/#2782/#2783):** signals that could never drain now stop filing. `agenda-quality` excludes *terminal* rejections (deterministic `ambiguous-native-and-ocr`/`corrupted-native-text` on unchanged bytes: `review/29` §8), and the agenda stage skips re-OCRing them; the excluded population stays visible through a report-only `agenda-quality-settled` finding (never filed as an issue). `deferred-audio` fires only past `DEFERRED_AUDIO_ALERT_THRESHOLD` (5) or when an episode has exhausted `DEFERRED_AUDIO_STUCK_ATTEMPTS` (8) retries, so ordinary transient backoff stays silent. Generated served-only chapter sets (concat) and `RemapStage`'s remapped sets are both stamped `served:<plan-signature>@<edl-digest>` so a stale set is detectable — the signature alone cannot distinguish two plans of the same planner set, which is exactly a re-plan that leaves `Timeline.version` unchanged — with `_needs_chapter_remap` comparing the digest so remappable chapters are reprojected after such a re-plan, and the `timeline-chapter-out-of-range` guidance/finding naming the remedy that applies (write-once for generated sets, a remap for retained source-time markers). `roster-quality`/`agenda-quality` examples keep their full resolution text (500 chars) instead of being cut at 180. **Extended 2026-12-23:** recorded dispositions suppress decided `unexpected-body` rows and scoped runs keep catalog totals (#3465); non-transient audio failures settle after 8 attempts (#3466); daily rotating dead-enclosure probes (#3457, #3470). **Extended 2026-12-26:** audio failures that no retry could clear (100+ cut filters, multi-part meetings behind a completed timeline marker, publisher error pages) are fixed (#2781); multi-part meetings publish without unreadable parts, marked partial, and failures keep a short detail. **As-built design summary + update log:** [review/74](74-feed-health-design-and-update-log.md). |
| **H4 stale-feed lifecycle + provider-migration continuity** | umbrella [GH#970](https://github.com/BashfulBits/city-meeting-podcasts/issues/970), slices [#971–#975](https://github.com/BashfulBits/city-meeting-podcasts/issues/971) | **Shipped 2026-07-22** | Frozen design: [`review/37`](37-stale-feed-lifecycle-and-provider-migration.md). PR [#976](https://github.com/BashfulBits/city-meeting-podcasts/pull/976) shipped stable logical source identity, fail-closed migration reporting for historical-copy and forward-only provider cutovers, and the reviewed four-state lifecycle. PR [#977](https://github.com/BashfulBits/city-meeting-podcasts/pull/977) shipped capped native cohort/incident reconciliation and conclusive recovery/committed-disposition closure. PR [#978](https://github.com/BashfulBits/city-meeting-podcasts/pull/978) shipped collaborator-authorized `/stale pause\|dormant\|retire` commands that create deterministic validated review PRs. PR [#990](https://github.com/BashfulBits/city-meeting-podcasts/pull/990) supplied the resumable migration tool and converted all 11 legacy GH#774 rows to native children #979–#989 with exact `first_seen` preservation and Operations Project metadata. The children now own real-world triage; GH#774 closes automatically when they resolve. No pipeline-version bump or automatic audio/ASR backfill. |
| H5 stage backlog manifest + prioritization policy | #41, R2 | L3 | **Shipped** ([#263](https://github.com/BashfulBits/city-meeting-podcasts/pull/263) ordering engine + [#264](https://github.com/BashfulBits/city-meeting-podcasts/pull/264) manifest/sidecar/status/light-ordering + [#265](https://github.com/BashfulBits/city-meeting-podcasts/pull/265) global two-pass enrich queue) — hybrid manifest (`citypods/ops/workqueue.py`); behavior-preserving deterministic default; comparator registry (windowed `recency`/`within_days`, partial `city_order`, …); diarization-forward artifact-keyed schema; global queue. `recent_archive` is active for the bounded per-body 501–2,000 cohort in review/39, while `deep_archive` remains metadata-only. Design frozen in [review/12 §H5](12-hardening-and-efficiency.md#h5--stage-backlog-manifest--configurable-prioritization-policy). Deferred to H6b/H9: competitive lease acquisition + per-item persistence. |
| Body-aware tiered retention + bounded archive backfill | maintainer-authorized 2026-07-26 | L3 | **Shipped** (see CHANGELOG "Body-aware three-tier retention") — explicit deviation from §6's previously deferred archive-backfill: all feeds move to 500 RSS-visible / 2,000 full-artifact / 10,000 metadata per canonical body, unioned in the shared source archive. `feed_visible_first` protects publication while the 501–2,000 cohort drains within the existing wall-clock budget. Design: [review/39](39-body-aware-tiered-retention.md). |
| H6a ASR benchmark workflow (`asr-bench.yml`) | #1 | L3 | **Shipped** ([PR #256](https://github.com/BashfulBits/city-meeting-podcasts/pull/256)) |
| H6b separate audio + ASR workflows, sharded | #1, R1 | L3 | **Shipped** ([#273](https://github.com/BashfulBits/city-meeting-podcasts/issues/273)) · `enrich.yml` replaced by `audio.yml` + `asr.yml` (own `audio`/`asr` concurrency groups, `strategy.matrix.shard`=4); `enrich --shard K/N`/`--source`/`--lane {audio,transcribe,align}`; `run.py` filters cities by source-atomic weighted `shard_assignment(source_key)` + threads the lane into the two-pass queue; Audio weights pending playable/unknown work by expected served duration and gives availability-withheld recovery probes only a small fixed cost; **scoped `push_state(only_prefixes=)` + `reconcile_state(full_run=False)`** so shards don't clobber; `audio.yml`=`--lane audio`, `asr.yml`=`--lane transcribe` with `asr-transcribe` only; **`align` lane implemented but unscheduled** and assigned the separate `asr-align` extra (forced alignment deferred — caption feeds get fresh ASR meanwhile); provider leases reserved for H14 except Granicus media fetches now have a targeted cross-shard lease. **Follow-up fix (2026-06-16, `fix/cross-lane-record-clobber`):** the per-shard scope did not cover the *cross-lane* lost update — the audio and ASR workflows write the same `source_key`'s `episodes.json` at overlapping times, so a late ASR run re-uploaded its start-of-run `audio` block over freshly hosted audio (`hosted_audio −16`). Scoped pushes are now **foreign-block-preserving** (`records.protected_blocks_for_lane`/`merge_preserving_foreign`, `statesync.push_records_merged`) and `stages.LANE_STAGES` keeps each lane to its own work-class stages. Block/lane registries extend to the `diarize` lane (review/12 §H5/§H6). **Deferred:** per-stage object files (`audio.json`/`transcript.json`/`speakers.json`) to remove the shared `episodes.json` read-modify-write entirely (closes the residual TOCTOU window — §6). |
| H7 contributor/agent handoff docs | #57 (partial), R9 | L3 | **Shipped** (this doc set: AGENTS/CLAUDE/ARCHITECTURE/CONTRIBUTING + templates) |
| H8 4-core runner saturation (ffmpeg `-threads` + memory admission + killable ASR process) | new | L3 | **Shipped** ([PR #235](https://github.com/BashfulBits/city-meeting-podcasts/pull/235)); 2026-06-18 follow-up replaces length-growing dynamic loudnorm and parallel-trim buffering with versioned bounded-memory multi-mic speech mastering (sample-accurate streaming timeline → high-pass → `dynaudnorm` → compressor → measured linear loudnorm), fixed 768 MiB reservation, phase-specific native admission, a constant-gain + short-lookahead limiter fallback for peak-constrained material, and gradual content-addressed remastering. 2026-06-20 follow-up moves local ASR into a persistent killable subprocess and persists per-episode exponential timeout backoff so one native stall no longer poisons the rest of a shard. |
| H10 ASR alignment fix (`WhisperModel.align` AttributeError + fallback gap) | new | L3 | **Shipped** ([PR #232](https://github.com/BashfulBits/city-meeting-podcasts/pull/232)); superseded for provider text by WhisperX known-text alignment: source markers are cleaned and remapped to served windows, raw word coverage is gated at 90% before interpolation, and below-gate candidates are marked ineligible for provider-align and return to the full-ASR queue without same-pass transcription. `PROVIDER_ALIGN_PIPELINE_VERSION=5` gradually reprocesses stale provider-align artifacts through recipe-versioned terminal leases; full-ASR artifacts remain unchanged. Version 5 also corrects the internal worker to pass the configured WhisperX CTC model rather than the faster-whisper transcription model. |
| H11a deploy resilience — native work gate + one-slot audio lane + concurrency tuning | new | L3 | **Shipped** ([#239](https://github.com/BashfulBits/city-meeting-podcasts/pull/239)/[#241](https://github.com/BashfulBits/city-meeting-podcasts/pull/241)/[#242](https://github.com/BashfulBits/city-meeting-podcasts/pull/242)/[#243](https://github.com/BashfulBits/city-meeting-podcasts/pull/243)/[#244](https://github.com/BashfulBits/city-meeting-podcasts/pull/244)/[#246](https://github.com/BashfulBits/city-meeting-podcasts/pull/246)/[#247](https://github.com/BashfulBits/city-meeting-podcasts/pull/247)) |
| H11b deploy resilience — render-only deploy | new | L3 | **Shipped** ([#272](https://github.com/BashfulBits/city-meeting-podcasts/issues/272)) · `deploy.yml` stripped to render-only (no ffmpeg/ASR, `actions: read` dropped); heavy phase → new `enrich.yml` (own `enrich` concurrency group); **render writes only `docs/`** — `build()` gates `save_records`/`push_state`/`reconcile_state` off `--phase render` so the enrich workflow is the sole record writer (closes the lost-update record-write race); `statesync.push_state(only_prefixes=)` + `reconcile_state(full_run=)` scope hooks ready for H6b sharding. Precedes H6b. |
| H11c deploy resilience — graceful SIGTERM + mid-run checkpoint | GH#377 | L3 | **Shipped** (GH#377 closed 2026-06-20, [#386](https://github.com/BashfulBits/city-meeting-podcasts/pull/386)) · closes the gap noted above that `continue-on-error` can't catch a runner-level SIGTERM/lost-comms: the CLI entry installs a SIGTERM handler latching a process-wide interrupt the existing `StopSignal` predicate ORs in, so a GitHub cancel/lost-comms converts to the graceful-stop path (in-flight workers defer, the run still persists records + writes its `run_history` entry + pushes state). The global enrich queue persists every source as the **audio pass** drains (before the decoupled transcript pass) and again at the end — idempotent (append-only `merge_records`; `persist_source` no longer mutates the caller's notes list). Interrupted runs are tagged `interrupted`/`outcome:"interrupted"` in `run_history.jsonl` + `run_summary.json` and exit `143` (128+SIGTERM); a normal wall-clock/supersession yield is **not** an interrupt and stays exit `0`. Follows H11a/H11b. |
| H11d deploy resilience — retry `actions/deploy-pages` on transient backend failures | new | L3 | **Shipped** ([#822](https://github.com/BashfulBits/city-meeting-podcasts/pull/822)) · two `Build & Deploy` runs on 2026-07-05 failed at the `Deploy to GitHub Pages` step with GitHub's own generic `Deployment failed, try again later.` despite a clean render/upload and no overlapping Pages deploy (the `pages` concurrency group already rules out self-inflicted races) — a known transient hiccup in `actions/deploy-pages` itself, not a build/render defect. `deploy.yml`'s deploy step now attempts up to 3 times with backoff (15s, then 30s) before failing the job; unrelated to H11a–c (no SIGTERM/queue/record-write path involved). |
| H12 transcript artifact rework (segment VTT + word-JSON + version-aware re-transcribe) | #249 regression, R2/#7 | L3 | **Shipped** ([PR #253](https://github.com/BashfulBits/city-meeting-podcasts/pull/253)) |
| #39 per-provider rate limiting (incl. Retry-After clamp) | #39 | L2→L3 | **Shipped** ([#274](https://github.com/BashfulBits/city-meeting-podcasts/issues/274)) · process-global `HostRateLimiter` (per-registrable-domain cap from `provider_rate_limits`) acquired by **both** `GuardedHTTPAdapter.send` **and** the ffmpeg/ffprobe fetch paths (`media.py`, `concat.py`) — the H6b storm was ffmpeg, not `requests`, so capping only the adapter would have missed it; Granicus follow-up adds B2-compatible soft `provider_distributed_leases` around media reads across the four audio shards (initially 6 after 2026-06-15 overlap probes, reduced to 2 by GH#300 Phase 1) plus `rate_limited` classification and a circuit breaker (initially run-local, now storage-shared and tenant-scoped in the #337 follow-up); Granicus 403 backoff lifted into the shared retry (403 in `status_forcelist`, Retry-After clamp kept); also fixed the H6b regressions it surfaced: truncation guard (encode < 50 % of declared duration → #120 backoff, not hosted), source-atomic weighted `shard_assignment` (no empty `audio (0)`, large sources packed first), responsive 0.5 s ffmpeg poll (honest `seconds=`). Design: [review/12 §#39](12-hardening-and-efficiency.md#39--per-provider-rate-limiting-sequence-with-h6b) |
| **H16 Granicus proxy validation + recovery simplification** | [GH#353](https://github.com/BashfulBits/city-meeting-podcasts/issues/353) | L3 | **Shipped** (GH#353 closed 2026-06-24) · shared GitHub egress reputation—not request shape or the configured concurrency ceiling—caused the Actions-runner 403s. PRs #368–#370 shipped a tenant-allowlisted authenticated Cloudflare Worker and a direct-first, single-Worker-attempt fallback inside the unchanged 1-local / 2-distributed envelope. Audio #46/#47 supplied favorable transport evidence but exposed missing acceptance automation, identity proof, generic signed-URL redaction, and a separate need to represent city-supplied empty/invalid recordings without publishing them. **PR1 acceptance reporting shipped in [#405](https://github.com/BashfulBits/city-meeting-podcasts/pull/405); PR2 identity invariants + generic subprocess redaction shipped in [#406](https://github.com/BashfulBits/city-meeting-podcasts/pull/406).** Every Audio shard now proves stable Granicus record/artifact identity and strips signed media queries and credentials from subprocess surfaces, so qualifying runs receive a real identity verdict instead of `not_reported`. **PR3a durable media-availability classification is implemented:** an explicit, versioned `media_availability` verdict (available / suspected/confirmed empty / missing / invalid / recovered + operator override) rides the audio lane's existing silence-detect decode, withholds empty/missing recordings from both feeds and `AudioStage` while metadata stages continue, requires two independent successful silent fetches to confirm (transport failures never confirm), and recovers automatically — all without bumping the audio pipeline version. **PR3b bounded proxy evidence + weekly review digest is implemented:** `availability-digest.yml` / `scripts/availability_digest.py` deterministically sample new/changed empty-recording candidates, emit untrimmed + silence-trimmed low-bitrate proxies plus redacted evidence JSON, and open/update one rolling digest issue only when candidates exist. PR3 narrowly promotes the record/evidence substrate of the Phase-R provider-failure design while leaving presentation/query UI in Phase R. **Identity-mismatch follow-up resolved:** Audio #54 and #56 each failed `identity` with a lone `audio_key`/`audio_spec_hash`/`audio_url` mismatch — a false positive. Proven from #56's per-shard log: an episode's recipe changed mid-run and its re-encode probed a new duration, then the **upload failed transiently** (B2 `ServiceUnavailable`); `materialize_audio` had written `audio_duration_served` before `put_file`, leaving the record carrying the new duration while still pointing at the prior valid artifact, so `verify`'s duration-change branch flagged the retained old key/spec/url against the fresh recompute. Fixes: (1) the encode commits `audio_duration_served` atomically *after* a successful upload; (2) `verify` skips the key/spec/url comparison when the artifact identity is unchanged from capture (pending re-encode, not corruption — generalizing the earlier `legacy_ok` exemption, which was a misdiagnosis: the spec was a real hash, not `"legacy"`). The `stale_leases_reaped` correlation was common-cause, not causal; all six runs (51–56) had **zero** circuit/parking/canary activity. Separately filed ([GH#421](https://github.com/BashfulBits/city-meeting-podcasts/issues/421)): per-board vs combined feeds with divergent `feed_urls` get distinct `source_key`s, so the same meeting is encoded under two keys (duplicate CAS objects) — efficiency/correctness, analogous to the ASR duplicate-source-view coalescing already shipped. This removes the only observed identity failures. **Circuit/parking/canary machinery removed:** six runs (#51–#56) showed zero circuit trips/deferrals/recovery probes, so the storage-backed rate-limit circuit breaker plus its queue parking and half-open canary recovery were deleted (`provider_circuits.py` → lean `provider_transport.py`, keeping only the per-tenant transport telemetry that feeds the H16 `transport` criterion; the `_run_enrich_global_queue` parking/canary block and `circuit_skipped`/`circuit_keys` plumbing are gone; H16 report schema → v2). The breaker was built for a concurrency-throttle hypothesis H16 disproved; aggregate load stays bound by the provider-lease ceiling and per-episode materialize backoff, and rollback to direct-only remains config-only (unset the two `GRANICUS_PROXY_*` secrets). The remaining open decision is direct-first vs sticky-Worker routing. Older GH#333/#337/#338/#352 proposals are absorbed: concurrency ramping is superseded; provider-media identity/coalescing and selective durable source reuse remain trigger-gated scaling work in [`review/16`](16-scaling-review-plan.md), not current H work. Design: [review/12 §Granicus follow-up](12-hardening-and-efficiency.md#granicus-media-reliability-follow-up-gh300--39-follow-up). |
| H16 duplicate-view audio coalescing | [GH#421](https://github.com/BashfulBits/city-meeting-podcasts/issues/421) | L3 | **Shipped** (GH#421 closed 2026-06-23) · per-board vs combined feeds with divergent `feed_urls` retain distinct `source_key`s, but entity-family audio shard affinity co-locates them and a run-local `(provider, stable uid, audio recipe)` cache fans one successful artifact pointer to every alias. New work encodes once into one deterministic CAS prefix; an existing valid alias artifact may instead become the shared winner. No source-key, UID, recipe, or pipeline-version change means no forced backfill; unreferenced old duplicates fall to normal orphan GC. |
| Retention planning boundary | [GH#1025](https://github.com/BashfulBits/city-meeting-podcasts/issues/1025), review/39 | L3 | **Implemented precursor; superseded operationally by the shipped body-aware policy.** Fresh observations still enter work only when they survive the exact final-persistence projection; review/39 changes that projection from source-wide prune to per-body tier union and activates bounded backfill for ranks 501–2,000. No pipeline version bump or forced artifact invalidation. |
| **Persisted stage completion + dirty-only scheduling** | [GH#1013](https://github.com/BashfulBits/city-meeting-podcasts/issues/1013) | L3 | **Implemented in the first 1.0 efficiency tranche, before R6/R7 rollout.** Episodes now carry a per-stage terminal envelope (`complete`, `complete-empty`, `deferred`, or `failed`) with stage version and deterministic relevant-input fingerprint. Legacy records are lazily inferred from existing artifacts; unchanged episodes are excluded before stage invocation, while URL/hash, repair, and version changes invalidate only their dependent stage. This is the shared prerequisite for R6/R7 feature stages and preserves the split audio/feed invalidation model. No output-affecting pipeline version bump or backfill is required. |
| Swagit tenant-page Worker fallback | [PR #1011](https://github.com/BashfulBits/city-meeting-podcasts/pull/1011) / [PR #1026](https://github.com/BashfulBits/city-meeting-podcasts/pull/1026) | L3 | **Shipped** · same shared-GitHub-egress-reputation signature as H16 Granicus, on a different host class. Paired local/GitHub-Actions probes (PR #1011, closed unmerged: `scripts/probe_swagit_transport.py`, `.github/workflows/swagit-probe.yml`) plus production Audio #257-#259 and the LLM tag-lane enrich showed every known Swagit tenant returning `403` (`server: awselb/2.0`) from GitHub Actions egress while residential requests succeeded. PR #1026 shipped the initial `/views/...` fallback. A recurring tag-lane failure exposed two remaining gaps: the workflow did not receive the proxy secrets, and chapter/video/download requests were direct-only. The follow-up wires tag and Audio and narrowly extends the direct-first fallback to `/videos/{id}` and `/videos/{id}/download`; redirects are never followed by the Worker and returned media targets retain Python SSRF validation. No pipeline-version bump or backfill. Per-tenant telemetry remains a possible follow-up because provider methods do not take `ctx`. |
| **H13 GPU/ASR execution-backend interface (+ `local` adapter)** | §5.5, [#271](https://github.com/BashfulBits/city-meeting-podcasts/issues/271) | L3 | **Shipped** (#271) · **pre-1.0 lock** · `citypods/compute/{base,local}.py` mirrors `storage/`; `base.py` types all task verbs (ASR + the reserved LLM verbs, first adapter lands R2) + `InferenceJob`/`JobResult`/`JobHandle` + `runtime_checkable` `Backend`; the `local` adapter wraps in-process faster-whisper fresh ASR and WhisperX known-text alignment; `TranscriptStage` routes through `backend.run_inference(...)`; `compute_backend: local` default. Design: [review/12 §H13](12-hardening-and-efficiency.md#h13--gpuasr-execution-backend-interface--local-adapter--the-pre-10-lock) |
| **H14 external transcription adapters** | H14b [GH#276](https://github.com/BashfulBits/city-meeting-podcasts/issues/276) · H14c [GH#277](https://github.com/BashfulBits/city-meeting-podcasts/issues/277) | L3 | **H14a substrate Shipped** ([#275](https://github.com/BashfulBits/city-meeting-podcasts/issues/275)); **local-fallback duration admission + routing-aware shard cost + canonical planner snapshot implemented**: external dispatch is attempted first, but a declined/`local` job above the configurable 4h in-process faster-whisper ceiling remains queued (`reason=external-required`) rather than becoming a runner OOM/retry loop. `TranscribeShardWork` separates duration-weighted local fallback from fixed-cost external dispatch, minimal blocked/deferred inspection, and zero-cost in-flight work so external-only long audio does not distort local runner balance. `asr.yml` now restores B2 state once in reconcile, emits a versioned source-atomic `ShardPlan`, and publishes the state snapshot plus plan as one immutable artifact consumed by all matrix shards, removing both assignment races and four duplicate full-state restores. The rolling 100-sample estimator remains the independent time-window guard. **H14b (Modal) Shipped** ([#807](https://github.com/BashfulBits/city-meeting-podcasts/pull/807), closed [GH#276](https://github.com/BashfulBits/city-meeting-podcasts/issues/276) 2026-07-05); **H14c (Beam) Shipped** ([#808](https://github.com/BashfulBits/city-meeting-podcasts/pull/808), closed [GH#277](https://github.com/BashfulBits/city-meeting-podcasts/issues/277) 2026-07-05). Both worker images install the **same version-pinned dependency set as the runner's transcribe lane** (`constraints/asr.txt`, no torch) and **bake the same pinned Whisper revision** (via `citypods.asr`, `ASR_MODEL_PATH`) on a digest-pinned **CUDA 12 + cuDNN 9** base (forward-compatible with a torch diarize step), per the dependency-policy umbrella [GH#804](https://github.com/BashfulBits/city-meeting-podcasts/issues/804). Modal's build genuinely stages local repo files at build time; Beam's remote build cannot ([GH#818](https://github.com/BashfulBits/city-meeting-podcasts/issues/818)), so `beam_app.py` resolves the same pins/model constant **locally** on the machine invoking `beam deploy` and bakes the literal values into the image spec rather than referencing the files by path. Both record per-claim **RSS/GPU-VRAM telemetry** to a CAS object that feeds **H14d** admission/chunking. First **live single-recording validation** (`max_claims: 1`) passed the [pre-live checklist GH#706](https://github.com/BashfulBits/city-meeting-podcasts/issues/706) (closed 2026-07-08) / handoff [GH#794](https://github.com/BashfulBits/city-meeting-podcasts/issues/794) (closed 2026-07-08, folded into H14d above). Smoke-testing surfaced a claim-accounting fix: `max_claims` counts **new transcriptions**, not items whose artifacts already exist — those are *adopted* (state reconciled, no GPU) without consuming a slot, so a re-run against a stale manifest scans past already-done head items to reach fresh work (bounded by `max_scan`, default `max_claims + 50`) instead of adopting the head item and stopping. Both must accept recordings above the local ceiling with bounded-memory, backend-independent chunk planning/stitching when required. They consume H17's pull/claim contract; adapters supply routing inputs but must not independently predict live GPU availability or assign ownership. Accepted external work contributes fixed dispatch cost, already in-flight work contributes zero, eligible local overflow contributes recording-duration cost, and work with no eligible backend contributes only minimal blocked cost. “Overflow to local” means local passes both duration/memory and runtime/deadline admission; unavailable external capacity is a queued routing state, not an ASR failure/backoff event. Prefer one external ASR+diarization worker flow for shared I/O/preparation/startup/artifact coordination, while keeping transcripts independently publishable, reconciling speaker identity meeting-wide, preserving the episode-level `transcribe`/`align`/`diarize` `InferenceJob` verbs, and acknowledging the neural models are distinct. Design: [review/12 §H14](12-hardening-and-efficiency.md#h14--external-transcription-adapters-modal--beam-free-tier-bounded-async-dispatch), [§H14b](12-hardening-and-efficiency.md#h14b--modal-transcription-adapter-async-dispatch-backend), and [§H14c](12-hardening-and-efficiency.md#h14c--beam-transcription-adapter-async-dispatch-backend-parallel-with-h14b). Mac-mini/AWS post-1.0. **Beam Cloud decommissioned 2026-12-18** (free tier discontinued): active Beam schedule stopped, `beam-deploy.yml` removed, and `compute_backends.beam` removed; Modal remains active. |
| **H14d GPU worker memory/admission optimization** | [GH#794](https://github.com/BashfulBits/city-meeting-podcasts/issues/794) | L3 | **Shipped** (GH#794 closed 2026-07-08, [PR #856](https://github.com/BashfulBits/city-meeting-podcasts/pull/856) + follow-ups #857/#860–864/#866) · H14d converted the first live Modal/Beam telemetry into the production pacing knobs now carried in `config/site_config.yml`: provider-cycle **dollar** budgets (`monthly_dollars`, `reserve_dollars`, `rollover_day_of_month`) plus backend hardware (`hardware.gpu_type`), per-backend preferred days (`modal=even`, `beam=odd`), fresh-work windows, long-meeting preference, and fixed-per-run / fixed-per-claim planning hooks for future diarize/combined flows. The budget ledger now reserves in provider dollars, learns runtime coefficients per backend/task/GPU/model/compute profile, settles Beam from YAML-configured dollars-per-runtime-second, and attempts Modal settlement from exported billing data before falling back to runtime-rate pricing. The current production posture stays deliberately conservative inside the container — **one active transcription at a time** — but raises **sequential** multi-claim ceilings so a worker invocation can actually spend the monthly budget on its preferred days. Measured GPU-type normalization on a fixed Denton pair selected Beam `RTX4090` and Modal `L4` as the default cost-efficient GPUs; H14d also added rerunnable canary entrypoints plus report support that surfaces claimable long/fresh backlog composition and recent telemetry samples. Live validation then found one more control-plane bug: external workers and `asr-worker-report` were trusting stale persisted `state/work.json`; they now rebuild a fresh manifest from canonical records and overlay only persisted operational sidecar state, restoring the real long-meeting backlog view (`91` backlog-long claims over 4h in the first post-fix report). The remaining `unknown duration` bucket is **not blocked** — those episodes stay eligible for claim and can be re-measured later by audio materialization or the hosted-audio/ASR path; they simply do not receive the duration-based long-first preference until a duration is known. Chunking remains **disabled by default** until telemetry shows a clear throughput or memory-pressure need, and any future chunked path still needs an explicit recipe/version story before it can change output. Design: [review/12 §H14d](12-hardening-and-efficiency.md#h14d--gpu-worker-memoryadmission-optimization). |
| **H14e Kaggle dual-T4 incremental-push ASR backend** | not yet filed | L3 | **Design ready, not built** ([review/73](73-kaggle-dual-t4-incremental-push-asr.md)) — replaces the retired Beam lane with Kaggle's free weekly GPU quota (T4 x2, `kaggle quota` is the authoritative cap). GitHub claims leases and pushes a kernel; the kernel runs the unchanged batched recipe and PUTs each result through a write-once Cloudflare Worker into R2 staging as it finishes; the harvester verifies, promotes to the final content-addressed key and adopts through the existing path (no new commit path, no pipeline bump). Five-PR sequence (PR 3 split into 3a primitives / 3b dispatch / 3c harvest): weekly budget cycle (**shipped**, #3295), ingest Worker (**shipped**, #3297), dispatch/harvest, kernel + canary, scheduling. `int8_float16` is a measured candidate behind an A/B gate, not an assumption. **GPU feed (2026-12-20):** the kernel prefetches (download and decode threads, ready-first dispatch, tmpfs decoded audio under a memory budget) and reports per-GPU occupancy and starvation; a shuffled 20-30 item canary measures it (review/73 §4.4). |
| H15 transcript-quality metric (periodic caption-trust scoring) | [GH#391](https://github.com/BashfulBits/city-meeting-podcasts/issues/391) | L3 | **Shipped** ([#883](https://github.com/BashfulBits/city-meeting-podcasts/issues/883)/[#884](https://github.com/BashfulBits/city-meeting-podcasts/issues/884)/[#891](https://github.com/BashfulBits/city-meeting-podcasts/pull/891); umbrella [GH#391](https://github.com/BashfulBits/city-meeting-podcasts/issues/391) closed) · the unmeasured "served captions are faithful enough to align against" assumption (why H6b's `align` lane was initially **implemented but unscheduled**) is now a periodic, per-source/body computed trust state instead of a one-time WER study. H15 consumes the shipped provider-transcript registry: city-provided documents stay downloadable as **Original city-provided transcript**, only own `<podcast:transcript>` until ASR/provider-alignment exists, and carry `float \| null` confidence. **No-regeneration invariant:** ASR, provider-transcript-align, and diarize invalidate only on timeline-plan or own-recipe changes; any key migration copies/aliases existing ASR VTT + word JSON instead of recomputing the ~1000 completed episodes. All three layers now ship in production: **L1** free acoustic-fit recorded *every run* from the `stable_whisper.align()` call we already make; **L2** an independent CTC forced aligner over rotating samples; **L3** a human-gold WER/CER calibration anchor with a persistent trend log. Output: per-source trust/confidence that gates `align`/provider-align vs `transcribe` routing + `/admin/status`, including route/calibration distribution, needs-attention rows, and the latest calibration snapshot. Provider-transcript rollout **PT-PR1–PT-PR7** (PT-PR1 shipped in [#452](https://github.com/BashfulBits/city-meeting-podcasts/pull/452); PT-PR2 implemented in [#456](https://github.com/BashfulBits/city-meeting-podcasts/pull/456) with provider-source candidate fetch/backfill and no ASR backfill; PT-PR3 implemented in [#457](https://github.com/BashfulBits/city-meeting-podcasts/pull/457) with render-only provider-original exposure and no ASR backfill; PT-PR4 implemented in [#458](https://github.com/BashfulBits/city-meeting-podcasts/pull/458) with migration-safe ASR key rebase, copy-first migration, and no ASR version bump; PT-PR5 implemented in [#459](https://github.com/BashfulBits/city-meeting-podcasts/pull/459) with provider-transcript-align work, served-time remap, confidence-gated promotion, and no ASR version bump; PT-PR6 implemented in [#460](https://github.com/BashfulBits/city-meeting-podcasts/pull/460) with provider-transcript-diarize work, independent `speakers.json`, transcript-preserving failure status, and no ASR version bump; PT-PR7 implemented in [#461](https://github.com/BashfulBits/city-meeting-podcasts/pull/461) with provider-transcript status/admin slices and no pipeline-version changes; the follow-up in [PR #1190](https://github.com/BashfulBits/city-meeting-podcasts/pull/1190) adds conservative Swagit TXT coarse-window alignment under `PROVIDER_ALIGN_PIPELINE_VERSION=3`, re-evaluating legacy TXT alignments while retaining VTT/SRT artifacts) and its H14b/H14c/H15 phasing are normative in [review/12 §H15](12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring); the concurrent-write lanes PT-PR5/PT-PR6 ride the shipped H17 Stage-1 owned-block merge on B2 (records stay on B2 → managed search-DB at Phase R; no R2 record migration). |
| **H17 distributed work/control-plane substrate** | [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390) | L2→L3 | **Implemented — PR1–PR6 all merged, [GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390) closed; unblocked H14b/H14c, both now live.** Promoted the implementation platform from [`review/17`](17-state-store-backend-evaluation.md) + [`review/18`](18-work-distribution-sharding.md) into Phase H: `RoutingStorage` + native R2 `put_cas()`; ownership-keyed per-episode transcript merge and per-`(source,uid)` planning; then the R2 pull-ledger/claim protocol external workers consume. This absorbs GH#340's durable scheduling concern: expensive work is checkpointed, leased, and reclaimed rather than preempted and restarted; a thin cron coalescer remains an optional Actions-cost optimization. H14b/H14c workers are pullers against this claim contract, not passive push executors. **PR phasing ([GH#390](https://github.com/BashfulBits/city-meeting-podcasts/issues/390) comments):** PR1–PR5 merged (`RoutingStorage`/CAS #393, Stage-1 ownership merge #394, `compute_budget.json`→R2 #395, work-lease ledger #397, live validation harness #403). **PR6 implemented (the final H17 PR):** the `DistributedProviderLeasePool` audio-throttle coordination moved from a list-and-sort FIFO candidate election to **per-slot CAS objects** (`provider-leases/<domain>/slot-<i>.json`, added to `COORDINATION_PREFIXES`); the old per-poll *list* was an R2 Class-A op, so the CAS model — which never lists and spends Class-A only on claim/renew/release — both simplifies and de-costs the one "hot" coordination path. Trade-offs: FIFO fairness dropped (the contract is the concurrency *cap*) and a soft N+1 reap-race, both fine for a rate limiter; the pool now requires a CAS backend and degrades to in-process-only on b2/local. Circuit/parking/canary were already deleted by GH#353, so PR6 was lease-pool-only; the PR5 validation harness gained a live provider-slot check. The cutover rides `audio_storage_backend: routing` (already flipped) and is exercised on the next live Granicus audio run. **Stage-2 work-lease reaper: config said on, but the sweep never actually ran until just now.** `work_lease_reaper_enabled: true` was set in `config/site_config.yml` (nested under `defaults:`) believing it flipped the reaper on, but `citypods compute reconcile`'s CLI read the flag at the config document root — a silent `False` fallback on every run, so `reap_work_leases()` was never invoked in production despite H14b/H14c being live. Found closing out [GH#706](https://github.com/BashfulBits/city-meeting-podcasts/issues/706) §6(b): a raw-ledger audit turned up 108 leased objects (90 past TTL) that dozens of scheduled reconciles had silently never swept. Fixed to read from `site_config["defaults"]`, with a CLI-level regression test. The 2026-07-06 canaries' "claim → artifact write → budget settle" and artifact-presence-⇒-done confirmations were real, but via the worker's own inline `adopt` path, not `reap()` — the TTL-based crash/preemption-recovery sweep itself is only now live-exercised. **H17's own review/18 §6 step 4 — converting in-Actions shards onto this same claim contract — is now tracked separately below as H19 since its trigger (a second/external worker class live) has fired; see that row, not here, for status.** **Records (`episodes.json`) stay on B2** — the [review/17 swing case](17-state-store-backend-evaluation.md) is **decided** *against* R2-CAS: per-uid lease ownership + the shipped Stage-1 owned-block merge make B2 race-free without CAS, and records migrate straight to a managed search-DB at Phase R (no B2→R2→DB double migration). So neither H14b/H14c nor the provider-transcript lanes need a record-store R2 migration. |
| **H18 timeline/audio integrity repair** | [GH#495](https://github.com/BashfulBits/city-meeting-podcasts/issues/495), feed-health timeline findings | L3 | **Shipped** (GH#495 closed 2026-06-28; GH#795 and GH#702 closed 2026-07-02). Feed-health now emits a `timeline-audio-integrity` JSONL artifact that separates container-only drift from stream-sample/EDL mismatch. Records support an audit-owned `integrity.timeline_audio` repair block, `/admin/status` reports the queue, `SourceMedia.duration_basis` records stream-sample concat probes, source-aware identity detection fixes GH#495 tail-only trims in both hash invalidation and render-path selection, and the timeline/audio/transcript stages consume targeted repair actions without global pipeline-version bumps. A guarded manual feed-health dispatch can stamp a named over-threshold repair cohort and compare before/after telemetry; the PR6 gate that enables `--persist-timeline-integrity` on the scheduled audit has landed. **Withheld/dead lifecycle ([GH#795](https://github.com/BashfulBits/city-meeting-podcasts/issues/795)):** withheld media is terminal for timeline-audio repair (no `rendered-duration-mismatch` for quarantined episodes), confirmed-dead media (`confirmed_empty`/`missing`/`invalid`) polls on a flat 30-day cadence (precedence over any repair flag, since the audit-owned integrity block can't be lane-cleared) instead of exponential backoff, and a repair flag bypasses only the exponential backoff for transient/broken-EDL episodes. **GH#702 PR6** (`silence:3` catalog re-trim, [#709](https://github.com/BashfulBits/city-meeting-podcasts/pull/709)) merged once parts 1–4 proved stable in production (zero `rendered-duration-mismatch` survivors, both stragglers self-resolved) — the single-file silence catalog now re-plans onto the stream-sample clock and drains under the existing stop budget. Design: [review/20](20-timeline-audio-integrity-repair.md). |
| **Unified storage reclaim + R2/B2 lifecycle backstop** | [GH#496](https://github.com/BashfulBits/city-meeting-podcasts/issues/496) (CR-SC-15) | L3 | **Shipped** (GH#496 closed 2026-07-07, [PR #846](https://github.com/BashfulBits/city-meeting-podcasts/pull/846) + hardening follow-ups). The weekly `audio-gc` workflow became **"Storage reclaim"** and now runs three backstops on its existing cron. (1) **Lifecycle-as-code** (`scripts/apply_bucket_lifecycle.py`, `citypods/ops/reclaim.py`): idempotently expires the control-plane validator's R2 scratch prefixes (`work-leases/__validate__/`, `provider-leases/validate-`) after 1 day — the infrastructure fix CR-SC-15 asked for, since a killed runner can't run the validator's best-effort cleanup — and sets a bounded B2 version-retention window (`defaults.b2_retention_days`, default 30d, read back from the live bucket before change); a guardrail refuses any R2 rule broader than a scratch prefix. (2) **Double-confirmed auto-apply GC** (`gc_audio.py --auto-confirm`): a scheduled run auto-deletes only orphans seen unreferenced across ≥2 runs past `defaults.orphan_quarantine_days` (default 21d, ledger `state/orphan-ledger.json`; a reappearing key resets — GH#421 flip-flop guard); manual `apply=true` (main only) still deletes all. (3) **Resurrection watchdog** (`check_reclaim_resurrection.py`): every delete is appended to `state/reclaim-log.jsonl` with a `recover_by` deadline (age-pruned), and a live record re-referencing a still-restorable reaped key opens a `priority:high` issue. **Two distinct windows** by design — the pre-delete *quarantine* (safe-to-delete-yet?) vs the post-delete B2 *retention* (time-to-undo?). Also promotes **"R2 = ephemeral/derivable only"** to a test-enforced invariant (`routing.py` `_EPHEMERAL_R2_PREFIXES`): a coordination prefix not declared ephemeral fails at import + in tests, so a canonical/backup-less record can't reach R2 (which has no soft-delete and is aggressively expired). |
| **H19 in-Actions transcribe migration to the pull/claim contract** | [GH#831](https://github.com/BashfulBits/city-meeting-podcasts/issues/831) | L3 | **Shipped** (GH#831 closed 2026-07-10, [PR #881](https://github.com/BashfulBits/city-meeting-podcasts/pull/881)); **handoff admission/drain tuning shipped in GH#1017**. `asr.yml`'s transcribe matrix is now `N` identical `citypods compute run-internal-worker` jobs against the same Stage-2 lease ledger H14b/H14c use; there is no transcribe `--shard K/N` plan artifact or fan-in path anymore. `compute reconcile` rebuilds the manifest from canonical records before sweeping expired leases, so queue-ordering changes are no longer gated on whichever enrich shard last happened to rewrite `state/work.json`. The shared pull-worker core lives in `citypods.compute.external_worker`, but the GitHub internal worker keeps a distinct supervision layer: a persistent killable local inference subprocess, hard `asr_local_max_duration_hours` admission, shorter-known-item preference, and claim-start gating that refuses any item whose conservative runtime estimate no longer fits before the earlier scheduled handoff or the 350-minute backstop. A queued successor closes admission but does not terminate a healthy admitted claim; lease renewal continues while it drains. The same runtime-estimate substrate external workers use now learns a separate `github-actions` coefficient so that admission shrinks automatically as the worker ages. A locally timed-out claim records ASR timeout backoff on the episode and abandons its lease back to the queue rather than failing terminally; a superseded claim abandons the same way but records no backoff. **Post-review hardening:** that backoff was initially write-only — nothing re-read `transcript_timeout_backoff_until` before a future claim, so `abandon()`'s instant no-TTL requeue let any worker (including Modal/Beam) re-claim and re-time-out the same poisoned recording every run. Fixed by gating `_admit_claim` (shared base class, not internal-worker-only) on the backoff window, and the daily `asr-worker-report` now opens/closes a tracking issue once a recording has failed `asr_timeout_notify_threshold` (default 3) times in a row. External-worker long-meeting preference remains an independent policy hook (`prefer_min_duration_hours`) rather than being baked into the shared loop, preserving future Beam/Modal specialization and keeping future internal diarize workers free to choose different admission heuristics on the same substrate. **Scan-budget accounting split (2026-12-04):** `max_scan` now bounds *acquired* claims for the internal worker, with cheap lease refusals moved onto a separate bounded allowance (`_INTERNAL_SKIP_ALLOWANCE_FACTOR` × the claim budget, default 4 × 256 = 1,024 probes); external workers keep R2B-01's charge-every-attempt accounting unchanged. Motivation, measured not assumed: on 2026-12-03 all three transcribe workers exhausted 256 probes on refused (terminal/held) leases, claimed **zero**, and exited after about four minutes of a 290-minute admission window, while 8,813 short candidates sat claimable and 7,647 leases were terminal `failed`. Reads stay hard-bounded (~0.58M R2 Class-B/month at five runs/day, three workers) rather than reverting to the ~3.88M/month the [R2 audit](r2-class-b-usage-audit-2026-10-18.md) measured before R2B-01. No pipeline-version bump and no backfill; reopening terminal failures remains the explicit operator action R2B-02 requires. Design: [review/18 §4.3, §6](18-work-distribution-sharding.md). |
| **H21 duration field consolidation + normalization** | [GH#868](https://github.com/BashfulBits/city-meeting-podcasts/issues/868) | L3 | **Shipped** (GH#868 closed 2026-07-10, [PR1–PR5 #869–#875](https://github.com/BashfulBits/city-meeting-podcasts/pull/875) + follow-up fixes). External-worker telemetry exposed a broader correctness gap: duration is stored and derived through multiple names (`duration`, `audio.duration_served`, `SourceMedia.duration`, `Timeline`/EDL spans, `WorkItem.duration_hours`, report fields), so ASR routing, external-worker reports, feeds, and repair audits can disagree. Consolidate persisted episode-level scalar duration to `source_duration_seconds` and `served_duration_seconds`; keep planned EDL duration derived from `timeline` rather than persisted as a third scalar. Add canonical accessors for both `Episode` objects and record dicts, migrate consumers off raw fields, and run duration healing in an audio-owned/pre-dispatch planner/reconcile normalization step. That step may probe hosted audio when `served_duration_seconds` is missing, but must emit a warning/metric because it means audio materialization failed to persist the canonical value; if no canonical probe is available, the field stays missing rather than being inferred from `timeline` or source metadata. A manual GitHub Action may optionally re-probe existing hosted audio once to populate `served_duration_seconds`; ordinary planner/worker/report paths must otherwise be record-local/manifest-local and must not introduce broad R2 object reads or lists. Design and PR phasing: [review/26](26-duration-field-consolidation.md). |
| **H22 reap only active R2 work leases** | [GH#1018](https://github.com/BashfulBits/city-meeting-podcasts/issues/1018) (child of [GH#1012](https://github.com/BashfulBits/city-meeting-podcasts/issues/1012)) | L3 | **Shipped.** `compute reconcile`'s Stage-2 work-lease sweep derived every candidate `(source_key, uid)` from the discovery index and GETted its lease key regardless of how many were actually claimed — proportional to the whole backlog (measured ~9–11 min probing 6,034 keys for zero active leases). Added a fixed/sharded CAS-managed **active-lease index**: `INDEX_BUCKET_COUNT` (64) bucket objects (`work-leases-index/bucket-<n>.json`, stable-hash bucket assignment) that `claim`/`renew`/`release`/`abandon` optionally mirror into (`update_index=True`, on by default for both external and internal ASR workers); `reap_indexed()` reads only the bounded bucket set and re-validates each entry against the real lease object (still claim authority) before applying the same settle/requeue/leave decision the original `reap()` uses (both share `_settle_leased`) — cost `O(active leases + bucket count)`, not `O(backlog)`. A rotating one-partition-per-run integrity sweep (keyed off `now.toordinal()`) recovers a lease whose index write raced a crash, without ever probing more than a fixed slice per run. `reconcile_compute(..., use_lease_index=False)` (`work_lease_index_enabled: false` under `defaults:`) reverts to the original candidate-probe `reap()` with no code change — the rollout escape hatch the issue asked for. No artifact pipeline-version bump. Design: [review/18 §4.7](18-work-distribution-sharding.md#47-active-lease-index-gh1018--implemented). |
| **H23 batched ASR transcript-record commits** | [GH#1019](https://github.com/BashfulBits/city-meeting-podcasts/issues/1019) (child of [GH#1012](https://github.com/BashfulBits/city-meeting-podcasts/issues/1012)) | L3 | **Shipped.** Each successful transcript commit called `push_records_merged()`, a whole-source fetch+merge+put of `sources/<src>/episodes.json` — on the largest inspected source (~5,480 records), 59 of one run's 93 successes each paid that full-file round-trip to durably record one uid's delta. The issue offered two options: per-episode/lane sidecars (Option A — the "per-stage object files" end-state review/18 §4.5 already deferred once) or same-source commit batching (Option B). **Decided: ship Option B now.** `ExternalTranscribeWorker` (shared by external Modal/Beam and internal workers) now coalesces successful commits into an in-memory per-run batch (`_pending_transcript_records`), flushed as one `push_records_merged()` call — still `owned_uids`-scoped exactly as the single-item call was — on whichever bound is hit first: 5 queued records, 1800s since the oldest, or unconditionally at end of run. (The age bound shipped at 120s first, then was raised to 1800s once every backend's `min_runtime_seconds` floor — 180–240s — was found to exceed 120s, which had been capping real-world batches at ~2 instead of 5; a regression test locks in a realistic per-item gap now.) Lease preservation needed no new keepalive machinery: `lease_ttl_seconds` (6–20h) dwarfs the batch window, and the existing per-item renewal thread keeps a queued item's lease minutes-fresh until it's queued. A failed flush leaves the batch in place for the idempotent owned-block merge to retry on the next queue or end-of-run flush. Media-decode-quarantine and timeout-backoff paths are unchanged (immediate, single-item pushes). No record-layout or schema change, so no migration/rollback plan is needed for this slice. **Option A investigated directly (not deferred on schedule) against R6/R7's actual record-shape additions and Backblaze B2's real, re-verified pricing (transactions are all free; the metered dimension is egress bytes, free up to 3× average monthly storage) — found not currently justified: worked from this project's own real `run_summary.json` numbers, unbatched commit volume sits well inside the free-egress ceiling (realistic case ~30–40× margin; worst-case-all-on-one-source ~1.4×), and Option A doesn't change that margin since it re-shapes per-commit size, not total bytes moved.** Deferred with concrete re-open triggers (flush telemetry showing real cost, the `diarize` lane going live, or the Phase-R managed-search-DB migration's own trigger firing) rather than "once R6/R7 ship." Design: [review/18 §4.8-§4.9](18-work-distribution-sharding.md#48-batched-transcript-record-commits-gh1019--implemented). |

**H6b transcript-lane implementation update (2026-08-11).** The scheduled `asr.yml` matrix now runs
both `transcribe` and `align` lanes. Provider transcript endpoints are probed for every discovered
episode; provider VTT with inline word timing is the only native-serving case, while cue-only VTT,
SRT, and TXT use the provider-transcript-align lane. H15 route decisions are source/body policy and
can dynamically select provider-aligned versus fresh-ASR output; active records and reports preserve
the text/timing provenance needed for the three-way quality review. After provider coverage is
complete, a distinct `transcript-asr-comparison` queue produces full ASR only when normal ASR work
is empty; it is H15 evidence and never replaces the served artifact by itself. See [review/12 §H15](12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring).

**Chapter-locator quality/routing decision (2026-10-02; implementation in this PR).** The frozen
manual-review-v2 matrix compares the baseline and transition-sweep prompts for five models across
39 meetings, with validated responses or explicit too-large classifications recorded for all 390
cells. Baseline is the production prompt. Route DeepSeek V4 Flash through 76,000 internal estimated
input tokens and Kimi K3 above that; the accepted/rejected V4 Flash evidence brackets this
conservative boundary. Set the locator lane's ingress budget to 800 logical jobs/day. GLM 5.3 Flash
remains optional small-context capacity and DeepSeek V4.1 Flash optional large-context capacity;
neither is wired until an operational capacity need is demonstrated. The evaluation README, frozen
packet/goldens, raw answer key, scorer, and matched-cohort outputs are committed under
`evals/chapter-locator/manual-review-v2/`. This production recipe change intentionally reprocesses
existing generated locator artifacts gradually within the lane budget.

**Current locator routing (2026-12-26).** Superseding that historical model split, DeepSeek V4
Flash remains primary through 76,000 estimated input tokens and MiniMax M3.1 Flash is primary
above it, subject to its configured input cap. Nemotron Ultra pools with the selected primary up to
200,000 estimated tokens. Size-eligible alternatives, Kimi K3.1 Pro, and Reflection Beam
Contributor (free Kilo route, `json_object`, 20,000 output) are failure-triggered backups after
2 failed attempts, with pooled queue accounting; see
[review/58](58-llm-pipeline-throughput-balance.md) for the decision and the limited live probe
evidence. Existing completed results remain reusable; the updated retry-policy fingerprint reopens
retry-exhausted work.

### Phase R — Research-Tool Surface (toward 1.0)

| **Bounded audio integrity audits** | [GH#1024](https://github.com/BashfulBits/city-meeting-podcasts/issues/1024) (child of [GH#1012](https://github.com/BashfulBits/city-meeting-podcasts/issues/1012)) | L3 | **Implemented in the first 1.0 efficiency tranche.** Audio records now persist the verified immutable key/spec marker, invalidated by a key/spec mismatch or a storage-backend generation/epoch change. Matching trusted pointers bypass routine prefix LIST/HEAD/GET work; a small dirty set uses direct existence probes and larger batches retain one bounded source LIST fallback. `scripts/audit_audio_integrity.py` and `audio-integrity.yml` rotate through 32 stable UID partitions, sweeping every trusted pointer in the day's partition (concurrent HEAD checks, no per-run item cap, so the full catalog is swept monthly regardless of size) under a wall-clock budget that skips remaining sources rather than failing the run; it clears missing pointers and the Audio completion marker and lets ordinary Audio repair them without changing episode identity. Legacy/changed/repair pointers remain fail-closed. No audio pipeline-version bump or byte backfill is required. |

**Implementation status checked against `main` (2026-07-14).** R1 is shipped in PR #897; R10 is
shipped in PR #899 with pacing hardening; R11's core phases are shipped in PRs #906–#908
(Granicus archive-first discovery, calendar composition/backfill, durable no-video rows, and Swagit
agenda/minutes links); R2 is shipped in PR #919; R3 is shipped in PR #920; and R4 static search is
shipped in commits `2f76744` and `60998a0`. R8 remains design-ready but unimplemented. **R5, R6 and
R7 are merged** (reconciled 2026-11-21): R5 tags in [PR #1186](https://github.com/BashfulBits/city-meeting-podcasts/pull/1186)
(2026-08-12), R6 moments in [PR #1271](https://github.com/BashfulBits/city-meeting-podcasts/pull/1271)
(2026-08-22), R7 diarization in PR #1331 (2026-08-29). Their human-calibration paths are retired;
LLM tag and moment admission now moves to judge consensus (review/49/53), which runs in shadow. R7
publishes names only through its fail-closed identity gate, on the Denton City Council shadow pilot; R12 is shipped in PR #927; R9 is shipped with full Renovate coverage, static CI guards, and ffmpeg build automation.
R11's broader vendor coverage (including OneMeeting/Agenda PE/CivicClerk cases) remains follow-up
work as catalog evidence warrants.

**R10 batching update (2026-08-22).** The high-volume v2 topic-tag caller batches new `queue_only`
tagger/prelabeler jobs across the tag lane's worker pool, including recursively split chapter
windows, and the chapter-agenda/chapter-locator lanes now collect their global queues through the
same bounded 1,000-job transport before replaying their existing finalizers against real durable
handles/results. `poll_batch` also chunks every v2 status request at that limit; the deferred sweep
treats a successful bulk pending observation as final for that sweep rather than re-polling every
handle individually. The tag dispatch cap/no-quota short-circuit, direct/v1 behavior, and terminal
recovery remain intact; no pipeline-version bump or backfill is required. See review/44 Phase 4.

**LLM producer-throughput telemetry (2026-09-20; implementation in
[PR #1760](https://github.com/BashfulBits/city-meeting-podcasts/pull/1760)).** Each LLM job-
submission workflow records payload-free aggregate producer disposition, ingress admission,
producer-stage gates, and bounded start/end v2 scheduler snapshots. The Actions summary and retained
artifact make it possible to separate absent candidates, cached or already-pending work, local caps,
ingress deferrals, stage-budget exits, and Worker-side scheduling limits. This is observability only:
it changes no pipeline version, job policy, route, or backfill behavior.

**Pending-accounting hardening (Shipped in
[PR #2487](https://github.com/BashfulBits/city-meeting-podcasts/pull/2487), 2026-10-18).**
Maintainer-directed debugging separates
client pending handles from actual coordinator occupancy. Fresh-process judge contract registration,
non-terminal treatment of local result-read failures, a bounded rotating pending audit alongside the
terminal feed, authoritative missing-id recovery, and corrected producer reservation/cache accounting
shipped in PR #2487. The audit uses existing batch primary-key reads and a B2 cursor, adding
no DO counters or pending-poll row writes. No producer/provider ceiling or pipeline version changes.
Retained Actions artifacts and summaries expose cap/reservation diagnostics, per-model judge room,
per-task poll outcomes, audit coverage and unresolved reads, plus existing UTC-day ingress and row
budget gauges; repeated observations and stage no-op reuse are not labeled as new jobs.
Live classification found 667 submitted agenda handles dating from September 25–October 7;
individual DO states still need authoritative reconciliation, rather than cancellation by age.
Evidence, cost contract, and post-deployment checks:
[October 18 investigation](evidence/2026-10-18-llm-pending-accounting.md).

**Deferred request fidelity (2026-10-23; implementation ready for review).**
Persist all LLM policy fields and retain explicit timeouts/output mode through sweep deadline
adjustment and reconstruction. A request-metadata format marker distinguishes new complete
capsules from legacy records; it is not a pipeline version and changes no recipe identity.
The sweep holds incomplete, unsubmitted legacy moments capsules for producer-led replanning.
The moments producer conditionally removes only the exact matching unsubmitted record after
reserving a normal capped slot, then rebuilds from current source inputs and lane policy.
Submitted jobs and valid results remain reusable. No quota, model pool, cadence, or backfill
change; legacy work recovers gradually on eligible producer visits. See the
[pending-deferral investigation](evidence/2026-10-23-moments-pending-deferrals.md).

**Moments invalid-cache recovery (2026-10-23; implementation ready for review).**
Batch HTTP 429 and per-job quota deferrals retain their response contract. Legacy moments handles
restore the known task contract on read, including already-submitted work; corrective requests
restore missing schema payloads. Moments schema failures conditionally discard the exact cached
answer after durable failure accounting, respecting the existing three-failure limit. Storage
failures retain recoverable state; unrelated/newer results and quality rejections remain intact.
No pipeline bump, catalog-wide invalidation, quota increase, or backfill is required. Existing bad
recipes recover on their next eligible producer visit, within normal ingress/provider budgets.
See the [investigation and reproduction](evidence/2026-10-23-moments-invalid-cache.md).

**Bounded dispatch throughput correction (2026-10-23; implementation ready for review).**
The stale four-job per-model allowance now matches the existing five-job bundle cap. A partially
filled head may use its existing bounded extension; the model frontier checkpoints with claim
diagnostics and restores after eviction. Idle-write coalescing, the 32-row lookahead, ingress,
provider, concurrency, and free-tier row limits remain unchanged. Claim
snapshots now carry their event time, distinguishing retained empty diagnostics from current
route capacity. No pipeline-version bump or backfill is required. The investigation separates
late-day reservation borrowing from exhausted lane ceilings and provider-day quotas; measured
account reads remain within the free allowance. See the
[production evidence and follow-ups](evidence/2026-10-23-llm-free-tier-throughput.md).

**Ingress-stat accuracy follow-up (2026-10-18; proposed).** Post-deployment Actions telemetry
matches the fresh-row ingress counter, including replays and the UTC midnight reset. The stats
reader incorrectly unwraps an already-normalized reservation map, displaying zero per-purpose
quotas and utilization. Read that map directly and use admission's four-unit legacy default;
no fresh-ingress counts, admission budgets, row writes, or pipeline versions change. Coverage
includes compiled and overridden maps, fresh/replay batches, cancellation, and UTC rollover.
Actions snapshots highlight three UTC-day job metrics: new DO job admissions, Worker requeues,
and completed jobs for runner validation. New job admissions no longer increment
`retried_today`. Pre-deploy legacy counts age out at UTC rollover without a reset or guessed
backfill. Existing failure diagnostics remain available; no new counters or row writes.
[Recorded comparisons](evidence/2026-10-18-llm-ingress-accuracy.md).

**Locator producer accounting fix (Shipped in
[PR #2482](https://github.com/BashfulBits/city-meeting-podcasts/pull/2482), 2026-10-18).**
The locator checks the current recipe's
canonical deferred record before reserving its per-run slot. Cached completions and submitted
handles do not consume new-work slots, even when episode metadata has not caught up; client-only
deferrals still count as new submissions. This corrects the cap without changing its configured
value, recipes, pipeline versions, or backfill policy. Worker-only replays whose client record is
missing remain conservatively subject to the producer cap.

**`chapter-agenda` repinned to Nemotron Ultra + generic backup-model infra (2026-09-13).** The
`chapter-agenda` lane's model moved from `mistral/mistral-medium-latest` (blocked by an
account-tier issue) to `nvidia/nemotron-3-ultra-550b-a55b:free`, with `gemini/gemini-3.1-flash-lite`
and `gemini/gemini-3.5-flash-lite` as backup models — the first consumer of new, generic
`LaneConfig.backup_models`/`backup_after_attempts` infrastructure any `queue_only` lane can now
declare (a job's Worker-durable `jobs.attempts`/`schema_retry_count` crossing a threshold unlocks
its backups; see `workers/llm-dispatch-v2/src/routes.js`'s `backupModelsActive`/`modelsForJob`).
`CHAPTER_AGENDA_PIPELINE_VERSION` bumped to re-queue the back catalog, alongside two bug fixes this
change surfaced: `AgendaChapterCandidatesStage.process()`'s reuse check now also compares `model`/
`pipeline_version` against the stored artifact (it previously reused/re-stamped a stale artifact
on any run where nothing else deferred), and a `"pending"` job stuck on a retired model is now
cancelled and re-dispatched instead of deferring to a dead job forever. Full design and rationale
in `review/46`.

**R10 deferred-sweep follow-up (2026-08-30).** The sweep now batches legacy queue-only v2
submissions, and an unresolved v2 status receives at most one recovery *batch*, never a singleton
poll fallback. Its JSON start/end summaries distinguish v1/v2 client-owned outstanding work, with
one bounded v2 coordinator snapshot for independent queue state. V1 deliberately remains unchanged
while it drains: no new R2 ledger, endpoint, or scan. The six-hour workflow is a bounded 30-minute
observation/retry pass (40-minute Actions timeout); a manual CLI invocation can still request a
longer drain. The first bounded production run exposed a pre-budget serial B2 snapshot scan, so the
loader now starts with a flushed phase event, uses 16 bounded concurrent reads, and reports
listed/loaded/omitted snapshot records; it stops admitting reads at the same wall-clock deadline.
No artifact schema, recipe, pipeline version, or backfill behavior changes.

**R10 legacy-v1 recovery follow-up (2026-08-30, [PR
#1349](https://github.com/BashfulBits/city-meeting-podcasts/pull/1349)).** The temporary, manual
`recover_v1_llm_dispatch_results.py` bridge now reconstructs only unfinished agenda/locator jobs
from durable B2 inputs when direct legacy `job_ref` provenance has already been lost. It imports a
completed R2 result only after a unique exact normalized-prompt and response-schema-shape match;
zero/multiple owners and one-to-many historical retry matches remain report-only. The main-only
workflow, structured scan/reconstruction metrics, changelog, review/44 exit plan, and regression
tests ship together. This remains a bounded v1-draining aid: it creates no B2 pending handles,
does not poll the Worker or delete R2 records, and introduces no artifact, recipe, pipeline-version,
or backfill change.

| Item | #/GH | Maturity | Breakout |
|---|---|---|---|
| **Consolidated issue-command workflow** | new (Infra), [PR #3060](https://github.com/BashfulBits/city-meeting-podcasts/pull/3060) | **Shipped 2026-12-08** — one `commands.yml` ("Issue commands") replaces `stale-commands.yml`, `r12-commands.yml`, `remedy-commands.yml`, `provider-catalog-commands.yml` and `review-issue-resolve.yml`; the seven days to 2026-12-08 measured 615 `issue_comment` runs, 610 skipped, two of the files executing no job at all, so one comment is now one run with every job keeping its own gate, `permissions:` block and serialisation | [ARCHITECTURE](../ARCHITECTURE.md) · [CONTRIBUTING](../CONTRIBUTING.md#reading-the-actions-run-list) |
| Reference-only provider chapter titles | [GH#1855](https://github.com/BashfulBits/city-meeting-podcasts/issues/1855) | **Closed 2026-12-01; default off; superseded by GH#2859 for title quality** | Deterministic candidate overlay. Maintainer labels on the main set (60 resolved candidates): the item is right for all 60 (location precision 60/60), but only 23 titles are complete — 37 are cut mid-phrase (30 of 31 on Dallas, which cuts at ~80–90 characters). The truncation rule was fixed (wrapped entries joined; whole entry up to 140 characters, else first clause, else word-boundary cut with `…`) and the changed candidates re-labeled: 35 of 60 titles complete, 25 still cut short, 0 wrong items. Closed 2026-12-01: deterministic titles will not get good enough, so title quality moves to the LLM lane (GH#2859). No LLM, backfill or pipeline-version change. |
| Tokenizer-count admission | new (Infra) | **Shipped** ([PR #3243](https://github.com/BashfulBits/city-meeting-podcasts/pull/3243)) | [`review/69`](69-tokenizer-count-admission.md) (frozen) · counted jobs admit on real tokenizer counts vs provider-token caps (token prompt cap replaces the raw chars/4 cap for counted jobs); uncounted jobs keep the legacy ratio path as a last-resort fallback. Deployed 2026-12-14 behind COUNTED_ADMISSION (compiled 0; flip is the §5 follow-up). Coordination shape for moments-split (#3223). 2026-12-17 follow-up implements the unified provider-token burst ledger and per-model learned tokenizer offsets; flip COUNTED_ADMISSION to 1 after that deploy. |
| Moments split packet design | [GH#3223](https://github.com/BashfulBits/city-meeting-podcasts/issues/3223), [GH#3272](https://github.com/BashfulBits/city-meeting-podcasts/issues/3272) | **L3 — enabled for oversize packets 2026-12-21** (`CITYPODS_MOMENTS_SPLIT=1` in `.github/workflows/moments.yml`; `CITYPODS_MOMENTS_FIT_SMALLEST` stays off); production gold set (32 episodes: 20 refused large + 12 stored-moments small) built; GLM dev follow-up recorded in `review/70` §6; mechanical/judge pass bar not recorded/met; pending unsplit job cancellation added; offline validation run 6/6; monitor tracker #3223 | [`review/68`](68-moments-split-packet-design.md) · chapter-boundary time-window split into the existing moments schema (moments-window-v1), adapting the shipped locator split (review/65). Maintainer decisions 2026-12-14: split if too big (checked before sending, measured ceilings not the static catalog); test small overlaps (30-60 s) first so a quotable moment near a cut is fully inside one part; code assembles summary points and decisions and dedupes pull quotes by transcript-match identity, then two extra model calls write the final episode_summary and rank all quotes globally (do not compare per-part scores across calls). **GH#3272 amendments (2026-12-17, review/68 §Amendments):** `MOMENTS_PIPELINE_VERSION` "2"→"3" stores the whole-meeting `episode_summary` as `Episode.moment_episode_summary` (text, model, prompt/pipeline versions, source, recipe hash) and re-extracts rollout-family episodes gradually — the backfill story is in the changelog; summary hard limit rises to 3,000 characters (model shown 1,200; per-chapter point hard 1,200, model shown 400); decisions cap 20→500; same-region decisions collapse to the highest-confidence row with other explanations kept in `also_explanations`; scorer counts overlapping/0.8-similar quotes and decisions as kept and gates seam loss only on quotes within 150 s of a cut; split summary-merge retries once (`SUMMARY_MERGE_PROMPT_VERSION` v3) and the merge contract asks for JSON only. Only refused/held episodes (tracker #3223) produce split work; the split adds no recipe bump of its own. Rollout waits on the section 8 offline production gold set (split vs unsplit, overlap sweep, pass bar; review/48 warns against splitting moments inputs by guesswork), then a monitored ship for the refused population (stats and quality watched for the first few days to a week). Re-split on live refusal mirrors the tags pattern. Built (branch `feat/3223-moments-split`): `moments_split.py` (window planner, per-part recipes, code merge, two merge-call contracts), `MomentsStage` split path enabled for oversize packets via `CITYPODS_MOMENTS_SPLIT=1`, pending unsplit job cancellation/discard before queuing parts, mechanical scorer + `evals/moments-split/eval_moments_split.py` harness and six-case offline `validate_moments_split.py` (all evaluation CLI scripts captured under `evals/moments-split/`); offline demo and validation pass the mechanical checks (coverage, validity, dedupe, near-cut gate; zero seam/decision loss), while live model quality and judge checks (d/f) remain unmeasured (`review/68` §Enablement and validation). |
| **Judged summary and decision candidates** | [GH#3272](https://github.com/BashfulBits/city-meeting-podcasts/issues/3272) | **L2 — shadow tasks implemented 2026-12-17; not gating** | [`review/71`](71-judged-summary-and-decision-tasks.md) · `summary` (per-chapter points and whole-meeting summary; `supported`, `neutral`) and `decision` (recorded outcomes; `supported`, `final`) join the judge stack in `config/site_config.yml` as `shadow`, with no thresholds; shared evidence helpers in `citypods/judging/evidence.py`, task-declared `candidate_attrs`/`claims` (`tasks.py`) so audit/report name no task, and a decision labeling sheet + validated-probe converter (`scripts/build_decision_labeling_sheet.py`, `scripts/decision_labels_to_gold.py`) under `evals/judge/decision/`. Nothing reads the judgments; candidates are unchanged; next: fill the sheet, record the measured error rate, build summary labels. |
| Agenda-grounded provider chapter titles | [GH#2859](https://github.com/BashfulBits/city-meeting-podcasts/issues/2859) | **Shipped** — serving enabled 2026-12-17; FLAME 64 kbps 2026-12-21 (PRs #3350, #3360, #3361, #3363); transcript title fallback enabled 2026-12-22 (GH#3270) | [`review/62`](62-agenda-grounded-provider-chapter-titles.md) · design frozen 2026-11-29: variant d, Particle → Nemotron → GLM per-chapter fallback (provider title only when all fail); test split clean 0.960, wrong item 0.040. Overlay (§12.2): `chapter-titles` lane (ratio 25), own `provider_chapter_titles` block, locator item cross-check (dev: 3 → 0 wrong items, 2 provider fallbacks), behind `provider_chapter_titles_enabled` (generation) and `reference_chapter_overlays_enabled` (serving), both false; 2026-12-01: app tests (review/62 §13.1) decided MP3 with ID3 chapters (art-only CHAP frames outside the CTOC) plus a spec-correct JSON sidecar hoped to work in the Apple Podcasts directory (a JSON-only minimal test, review/62 §13.2, showed no chapters or art in Overcast or Apple Podcasts on a plain feed); distribution plan review/62 §13.3: ID3 in the MP3 is primary, the JSON carries titled chapters only, description timestamps added, 45-character chapter titles, square opaque slide art; §13.4: agenda chapters span to the next one with slide entries nested inside, verified in Overcast and Pocket Casts iOS; §13.5: only LLM titles are embedded, and an episode is encoded to MP3 only after the title lane has finished it, never with provider titles); **step (c) built 2026-12-01, default off:** one renderer (`citypods/embedded_chapters.py`) behind `embedded_chapter_overlays_enabled` with the encode gate, C4 ID3 frames, titled-only JSON and agenda-only notes TOC from one stored plan, tag-only rewrite on reset, gate counts on `/admin/status`, enclosure `length` from `audio_bytes`; next (d) slide art via the `art_for` hook, (e) container backfill with GC/cost plan, ID3-vs-JSON sync audit; then enable; 2026-12-01 title quality (review/62 §14): absolute 0–5 rubric (`chapter_title_rubric`), short title (≤45 characters; five words advice only) for ID3, JSON and description timestamps, standard for the web; `titles-v2` prompt not adopted (rubric-only verdict, reversed by r3 below); Particle 1 no longer free, so re-freeze the chain as GLM (`low`) → Nemotron (dev within 0.01 of the old chain on the app title) — done (§14.9: lane `models`, `FROZEN_CHAIN`, all flags off); r3 short-title round (§14.10): GLM `titles-v2` beat GLM v1 19–7 and the rubric disagreed with the ranker between models, so `titles-v2c` (v2 minus the previous/next-chapter line) was run on dev (§14.11): v2's one-item shifts gone, GLM v2c → Nemotron app 4.777 with 0 served wrong items and 3 provider fallbacks (v1 2, v2 8); Nemotron on v2c (§14.12) is worse alone (item match 0.822 vs 0.885) but identical inside the chain, so the recommendation is v2c for the whole lane under one `PROMPT_VERSION` (pending maintainer adoption); maintainer requirement (§14.13): no fallback over 45 characters, so an item-window LLM tier (`citypods/chapter_title_window.py`: deterministic window from the locator, title-only prompt, names/numbers grounded) follows the meeting-level chain — on dev the four-tier chain titles 148/148 with 0 wrong items, 0 provider titles, app 4.784; r4 short-title round (§14.14): GLM window titles ranked at least as well as GLM v2c (11–7 overall, 3–3 where the titles differ substantively; head-to-head now split by cosmetic/minor/substantive difference), decided window-first (§14.15: 23 vs 31 calls on dev, a third of the tokens): the lane now sends the window prompt (`LANE_PROMPT_VERSION` window-v1, `PIPELINE_VERSION` 3, window checks, no abstentions), flags still off; §14.16: Kimi K3.1 Pro, Step 5 preview, gpt-oss-120b and MiniMax M3.1 flash on the window prompt, none beats GLM and MiniMax is the standby second tier (models unchanged); §14.17 sealed test of GLM window → Nemotron window: app 4.653, 0 wrong items, GLM titles 71/75 (4 strict `ungrounded` rejections), Nemotron failed 9/13 calls on test; §14.18 lane models now GLM → Nemotron → MiniMax M3.1 flash (flags off); standard titles over 75 chars fall back to the short title for 18–25% of GLM answers, kept by maintainer decision; §14.19 grounding accepts abbreviations, spelled numbers and acronyms (GLM `ungrounded` rejections: test 4 → 0, dev 1; every eval chapter gets an LLM title), and a chapter every model fails is encoded with the title-cased provider title clipped to 45 characters, so one failed chapter no longer blocks an episode's MP3; §14.20 **generation on 2026-12-02** (`provider_chapter_titles_enabled`, two-hourly `chapter-titles` workflow with Worker trigger), a shadow Title Case grounding rule recorded with each grounding rejection, and a rolling GitHub issue that reports it and recommends whether to enable it; §14.21 several meetings in one call, on since 2026-12-03 (`provider_chapter_titles_bundle_meetings`): 4.3x fewer calls on the eval set with test rubric 4.747 → 4.787, dev run without the count note 4.777 → 4.723, dev with the note not measured (route stalled); next: generation on (§13.5 step b) · short (~35) + standard (~65) titles for provider chapters as an additive, default-off overlay through the GH#1855 mechanism; provider-chapter gate unchanged. Frozen dev/sealed-test eval set, mechanical validators, blind human ranking rounds. Overlay PR follows the ranking; production backup-document attribution is a separate follow-up. The earlier sidecar overlay needs no audio, backfill or pipeline-version change; the 2026-12-01 MP3 decision does need a container backfill (review/62 §13.1). Step (d), square slide art with edge-colour fill (review/62 §13.7), is built and rides the renderer's flag. 2026-12-03 (review/62 §13.8): the title lane and the gate now cover every episode with chapters, including the ones we generated (provider-only before), so the MP3 backfill covers them; generated chapters are located by their evidence line (87% right against 33% by title) and concat part markers are skipped. Step (e) readiness (review/62 §14.24): `scripts/gc_audio.py` includes `.mp3` artifacts, `audit_episode_sync`/`check_embedded_chapters_sync` verifies ID3 `CTOC`/`CHAP`/`APIC` against JSON sidecar and notes TOC (with distinct-image fixture), and `audio.yml`/`audio-runner-image.yml`/`ci.yml` check `libmp3lame`. Per-request metering (review/62 §14.25): `ProviderChapterTitlesStage` reserves/settles `max_dispatches_per_run` once per bundled Worker request rather than once per pre-bundle meeting group. BeatAPI GLM recovery (review/62 §14.26): `beatapi_glm_5_3_flash_free` and `beatapi_secondary_glm_5_3_flash_free` un-paused with `reasoning_controls.low` after confirming bundled window calls drop from HTTP 524 at 125.34 s (default) to 26.31 s (`low`). §14.27 (2026-12-05): the Title Case rule is not adopted (GH#2966 closed; 0.16% rescued against a 1% bar) and its monitor removed; every rejected answer is now kept with its rejection (`failures[cid][i].answer`) so the 1,968 provider-title fallbacks (1.6%, target under 1%) can be studied. §14.28: a capital "A" item label is no longer read as a cut-off article, the fallback keeps item labels' case (600 "Item a") and cuts long titles between words; about 10,785 accepted titles are still position-only ("Item 65"), next to study with the fallbacks. §14.29: the agenda locator and item window (`LOCATOR_VERSION` 2: bare-marker lines, `#`/dotted/letter labels, heading paragraphs, leading item numbers) give a useful window to 4,574 of 10,793 position-only chapters (42 before) and 1,264 of 1,968 fallbacks (757); those chapters are reopened once, other titles kept; eval set unchanged; left: no agenda line, the 50,000-character agenda cap, thin windows, raw-PDF agenda artifacts. 2026-12-06: the agenda cap is now 3,000,000 characters (old-cap agendas re-extracted once), the 68 raw-PDF agenda artifacts were reset (GH#3018), and `/admin/status` reports chapter-level title sources and the fallback / position-only shares over finished episodes (review/62 §14.30 item 6). 2026-12-06: step (e) started, MP3 production on at 25 uploads per audio run with serving off (review/62 §13.5); next the throwaway-feed app check, then raise the cap. Transcript-window fallback (review/62 §14.30) built default off (`provider_chapter_titles_transcript_fallback_enabled`); the §14.30 item 5 eval came before enabling. 2026-12-10: §14.31 agenda windows now stop at the next line any chapter claims, are no longer cut at 12 lines, and cover every item of a multi-item chapter (eval unchanged within noise, fallback share not moved); §14.32 transcript eval done (41/42 accepted through the chain), enabling awaits the maintainer. 2026-12-17: step (f) serving enabled (`reference_chapter_overlays_enabled: true`) after the maintainer's throwaway-feed app check was clean, the daily sync audit had no embedded-chapter-sync findings, and `/admin/status` showed 17,957 gate-finished episodes, 0 awaiting titles, 0.87% provider-title fallback chapters and 1,484 MP3s; MP3 backfill continues at 25 uploads per audio shard per run. 2026-12-21: FLAME rollover (GH#3348) shipped: Clang-built FLAME libmp3lame with a build-time vector-path check (`FQ_NEON=1`, PR #3350), runtime encoder/bitrate switch with encoder and bitrate in the MP3 key and `embedded_audio` (default LAME 96 keys unchanged, PR #3360), bundle pin `7.1.6-flame2` (PR #3361), and production enabled at 64 kbps FLAME (`embedded_chapters_flame_enabled: true`, `embedded_chapters_mp3_kbps: 64`, PR #3363); 64 kbps four-episode validation passed (SNR 21.63 vs 19.10 dB, PESQ 4.4908 vs 4.4912, STOI 0.99645 vs 0.99609, WER 3.93% vs 2.64% on 1,324 words); existing 96 kbps LAME MP3s are replaced newest-first at 25 uploads per audio shard and old objects are cleaned by weekly `audio-gc` after the 21-day orphan quarantine (review/62 §15). |
| Meeting resource links (AI-extracted, verified) | [GH#2250](https://github.com/BashfulBits/city-meeting-podcasts/issues/2250) | **L2 — PR 1 merged (`citypods/resource_links.py`, unused, `resource_links.enabled: false`); PR 2 eval set + scorer built, **gold pending human labels** (`evals/resource-links/labeling-sheet.csv`); PR 3 `verify()` gate built (`citypods/resource_verify.py`, injected fetcher, offline tests, unused); PR 4 shadow `ResourcesStage` + `resources` record block + sidecar built, flag-gated and unregistered while `resource_links.enabled` is false; PR 5 render (`episode_resource_mentions_html` + permalink block, own heading, hashes include rows only when the flag is on) built, flag-off byte-identical; PRs 6–8 pending (6 = maintainer enable after eval; 7 = Tier 1 only if Tier 0 recall earns it)** | [`review/64`](64-meeting-resource-links.md) · venue decided: deterministic-first Tier 0 (agenda packet, statute/code resolvers, no LLM) with an optional later `r6-resources` lane; not bundled into `r6-moments` (recipe blast radius ~2,300 jobs) or a summarization lane (none exists). Model never emits URLs; separate labelled rendering, never in `ep.links`/`official_links`; default-off, 8-PR plan |
| Episode notes from moments data (sectioned summaries) | [GH#3272](https://github.com/BashfulBits/city-meeting-podcasts/issues/3272) | **L2 — design note + throwaway prototype (`scripts/prototype_episode_notes.py`); sequenced after the meeting-page design** | [`review/70`](70-episode-notes-and-meeting-page.md) |
| Per-meeting permalink pages | #46/GH#157 | **Shipped** (#897, 2026-07-13) | [`review/13`](13-per-meeting-pages-and-search.md) Part A · playable meetings get player/transcript/chapters/agenda/deep-links; unavailable recordings retain civic metadata and canonical provenance with a clear no-recording notice · implementation `1790c9f` plus review fixes `20cc5ed` |
| **Rate-limited LLM dispatch Worker** (new, Infra) | new | **Shipped** (#899, 2026-07-13; pacing hardening followed); **extended multi-provider** (review/41, 2026-08-06) · **ROADMAP R10** | [`review/27`](27-llm-backend-and-provider-routing.md) §Worker · Cloudflare edge pacing for tightly rate-limited providers; asynchronous enqueue/poll transport for R2's `JobHandle` path, R2 persistence, bounded queue pacing, and reconciliation-safe polling. [`review/41`](41-multi-provider-llm-dispatch.md) extends the single-Mistral Worker to Gemini/DeepSeek/OpenRouter with a per-route/per-account R2 ledger and multi-account key rotation; its 2026-08-13 ready-marker hardening makes the Free-plan cron selection O(1) in queue depth and supplies an offline migration for pre-index pending records. **Free-plan CPU/throughput work ([`review/43`](43-llm-dispatch-cpu-reduction-plan.md), PR #1219, 2026-08-14):** production `cpuTime` by deployed version drove P50 from `11` to `8` ms and proposes raising `BATCH_CONCURRENCY` to 2 (deployed configuration remains `1/1` until this merges) (measured `8.2`/`9.9`/`15.5` ms at N=1/2/3, and per *request* `8.2`/`4.95`/`5.2` — N=2 is the optimum on both axes; N=3 is superlinear from three resident canonical records). Cost is driven by **R2 operation count**, not bytes: the Worker's own JavaScript is ~`0.4` ms of the `8` ms. Landed: ETag-carrying lease and reservation release, cached ICU formatters, lazy marker-policy parsing, up-front rate commit at every batch size with the concurrency ceiling enforced in memory, one keyed R2 delete per batch, and in-place deferral of heads waiting on short route pacing (a blocked head cost 4 operations — more than a dispatch — and now costs none). **Open, quota-driven:** the Worker is the one component not following the [`COORDINATION_PREFIXES`](../citypods/storage/routing.py) rule — it keeps multi-megabyte prompts on R2, and Class A operations bill *per account*, so dispatch alone is **~43% of the shared 1M/month free tier** at today's throughput. Phasing in review/43: (1) fold `locks/cron.json` into the rate ledger as `state/dispatch_coordinator.json` (shipped in PR #1229; 5 operations → 4 on a dispatching tick, and 4 → 2 on an idle tick); (2) **split the canonical record — control state stays on R2 for the enqueue idempotency CAS, prompts/results/markers move to B2**, roughly doubling the R2-bounded ceiling from ~6,700 to ~11,100 jobs/day (26% of the tier at today's volume; 50,000/day needs the control record off R2, which is step 4, not this one); (3) batch enqueue/poll once throughput passes ~15,000 jobs/day, which addresses the separate 100k/day *Workers request* cap; (4) then choose Workers Paid (`$5`) or a Durable Object coordinator. Rejected with measurements: Queues on the Free plan (10k ops/day, only 16% above the cron ceiling) and Cloud Run for dispatch (bills I/O wait, which Workers do not). **L3 parallel successor (maintainer-directed, 2026-08-17; matured L2→L3 same day after a capacity reconciliation):** [`review/44`](44-bounded-bundled-llm-dispatch.md) specifies an opt-in DO/B2 cron-pull v2 deployment: each existing one-minute Worker tick atomically claims up to four jobs from one SQLite coordinator. It prefers `priority=0` jobs, then distinct routes, then larger conservative jobs, and returns route-local `wait_ms` plans across a 25-second dispatch window; same-route work is admitted only when normal and late timing remain safe. `completeBatch` settles actual attempt start/end time and usage; rare 429s are fenced with a retry-authorization RPC. It has B2-only payload/results, explicit Worker/DO/row-write caps split between ingestion and dispatch-lifecycle, bulk ingress/poll APIs, and a priority-ordered Phase 1–4 build sequence. **Capacity reconciliation (2026-08-17):** the design was prompted by ~126k dispatch-Worker invocations in one day, which turned out to be predominantly v1's un-batched per-job ingress path during an agenda/chapter backfill, not real LLM-call volume (~2,600 that day per AI Gateway); real aggregate free-route capacity (`config/provider_limits.yml`) sums to ~66,620/day, ~15x the ~5,000/day steady-state target, so a previously-drafted Cloudflare Queue push was re-evaluated and rejected again — the actual Free-tier bottleneck is Worker CPU-per-invocation and the shared DO SQLite row-write budget, not provider throughput, and Queues don't relieve either. Migration/coexistence uses a split-cap strategy (v1 and v2 route ledgers each halved against real provider limits while both are live, flipped to 1x once v1's backlog empties) rather than a bespoke pending-record migration tool. v1 remains production until v2's Phase 1 (ingest cutover) lands and Phase 2/3 (paced dispatch, coexistence exit) pass their parity and canary gates. **Phase 1 shipped** ([PR #1253](https://github.com/BashfulBits/city-meeting-podcasts/pull/1253), 2026-08-18): `workers/llm-dispatch-v2/` ingress Worker and SQLite-backed `LLMSchedulerDO` coordinator, `enqueue_batch`/`poll_batch` on `LiteLLMBackend`, and batch v2 polling in `llm_deferred_sweep.py` — the ingress Worker performs zero B2 I/O itself (client-side payload staging only), matching review/44's connection/subrequest-limit revision. `schema-retry`/`resolve-unknown-batch` land as inert/stub endpoints pending Phase 2's dispatch machinery. v2 stays dormant (no route currently selects `llm-dispatch-v2` as a transport) until Phase 2 wires paced dispatch; v1 remains the only production transport until then. **Production incident fix (2026-08-18):** wiring `LLM_DISPATCH_V2_URL`/`LLM_DISPATCH_V2_AUTH_TOKEN` into the six `queue_only` call-site workflows (the first incident report) did not by itself move traffic to v2 — `enqueue_batch`/`poll_batch`'s payload I/O routed through production's `RoutingStorage` (B2 primary + R2 coordination), whose coordination-prefix allow-list correctly excludes `payloads/`/`results/`, so every write hit the router's own non-`cas_capable` B2 guard and raised `NotImplementedError` before the batch ever reached the Worker — `citypods-llm-dispatch-v2`/its DO saw zero traffic while every call kept falling through to v1. Fixed in `_storage_client()` (reach past the router to its `.primary` B2 backend directly, matching this section's own original "write payload with `b2_from_env()`" design), with a regression test against the real `RoutingStorage`; see review/44's Phase 1 revision notes. **Three more hotfixes followed the same day before v2 carried a single real request** ([PR #1257](https://github.com/BashfulBits/city-meeting-podcasts/pull/1257) stale-v1-backlog reconcile storm + Workers Logs config; [PR #1258](https://github.com/BashfulBits/city-meeting-podcasts/pull/1258) `dispatch_v2_url` never wired into the tag/tournament backends; [PR #1259](https://github.com/BashfulBits/city-meeting-podcasts/pull/1259) `console.error`'s second argument silently dropped by Workers Logs; [PR #1260](https://github.com/BashfulBits/city-meeting-podcasts/pull/1260) **the actual root cause** — `LLMSchedulerDO` never extended `DurableObject`, so every RPC call failed from Phase 1's first deploy onward regardless of the other four fixes, invisible to this repo's own test suite because it calls the class directly rather than through the real binding). Full retrospective with guards for Phase 2–4 work: review/44's "Rollout incident retrospective (2026-08-18)". **Durable Objects rows-read overage (2026-08-27):** `LLMSchedulerDO` exhausted the Workers Free plan's 5M daily DO rows-read budget, failing every `jsrpc` call (cron dispatch, `enqueueBatch`, `pollBatch`) until the daily reset. Cause was structural, not load: `claimDispatchWindow` ran two `state`-filtered statements against `bundles` on every cron tick, `bundles` carried only its `bundle_id` primary key so both planned as full scans, and **nothing in the codebase ever deleted from `bundles`** — so cost was 2x the row count of `bundles` and grew with every bundle ever claimed (reads climbing steadily while writes stayed flat at ~21k is the signature). Instrumenting the real coordinator attributed **6,400 of a tick's 6,424 rows read (99.6%)** to those two statements at 3,200 accumulated bundles. Fixed with `bundles (state, created_at)` (**6,424 → 30 rows read**, same tick and table sizes), retention for the two never-deleted bookkeeping tables (`bundles`/`attempts`, default 7 days, bounded per-tick delete budget, a bundle removed only once terminal *and* past its lease so no late `completeBatch` can lose one), and wiring up `purgePendingBatch`/`confirmPurge` — which shipped in Phase 2 *with tests* but were called from nothing, so terminal `jobs` rows and their B2 objects were never released. That wiring needed a second index, `jobs (state, updated_at)`: the purge query's age filter against the existing `(state, priority, created_at)` index would have read every terminal row (**60,189 → 367** VDBE ops at 6,000 terminal jobs), reintroducing the same defect in `SEARCH`-shaped disguise. A **consumption ack** (`/v2/jobs:ack-batch`, called once per poll chunk after `write_deferred` succeeds) replaces the 38-day timer as the real retention trigger, collapsing it to ~1 hour. Standing guard: `test/rows-read.test.js` asserts two invariants over the whole RPC surface — no statement may scan a traffic-growable table, and rows read must not grow against 10x accumulated history — validated by mutation testing rather than assumed. Two plausible, code-derived hypotheses (candidate fan-out; join drive-table choice) were both measured false first, one of them after a committed-then-reverted rewrite; full account in review/44's "Durable Objects rows-read overage retrospective (2026-08-27)". **Rollout compatibility migrations retired (2026-08-28):** both the `job_models` backfill and legacy `retryable` recovery migrations from Phase 2's rollout completed in production (confirmed via a Data Studio query showing both `scheduler.*_complete` flags at `1`), so their code, config knobs, and per-tick state were removed from `coordinator.js`/`index.js`/`wrangler.jsonc`; the `scheduler` columns they wrote are left in place on already-migrated instances rather than dropped. See review/44's "Retired: the rollout compatibility migrations". **Call-site batching follow-up** ([PR #1262](https://github.com/BashfulBits/city-meeting-podcasts/pull/1262), 2026-08-18): none of Phase 1's `queue_only=True` call sites had ever actually accumulated more than one job per `enqueue_batch` call despite the protocol/DO/client all being batch-capable since Phase 1 — confirmed via production Worker logs showing every request byte-identical to a single-job submission. Fixed with a shared `dispatch_job_batch()` helper (`citypods/compute/llm.py`) and batched restructuring of `AgendaChapterCandidatesStage`/`ChapterBoundaryLocatorStage` (`citypods/stages.py`) and `citypods/tournament.py`'s judge-comparison phase; `citypods/tags.py`'s own model-generation dispatch (`llm_tag_suggestions`) remains unbatched — not because its structured-output validation is hard, but because it recursively splits one episode into a variable number of jobs internally and `TagsStage` runs episodes through a worker-thread pool with a live incremental per-run dispatch budget, neither of which the three sites above have to handle — and the transcribe/align call sites are also still unbatched; both deferred to review/44 Phase 4. **AI Gateway custom-provider routing (2026-08-29, [PR #1327](https://github.com/BashfulBits/city-meeting-podcasts/pull/1327)):** every NVIDIA and SambaNova route 404'd through the gateway with no failover — 404 is not in either Worker's `retryableStatus` set. Cause was Cloudflare-side and undocumented: for `custom-` providers AI Gateway does not join the registered Base URL as its docs describe (`{base_url}/{provider-path}`), but rewrites the Base URL's **last path segment to a hardcoded `v1`** before appending the caller path — established by registering a throwaway custom provider against an echo service (`/anything/prefix` → `/anything/v1`). Providers registered at their `api_base` must therefore repeat that path in `ai_gateway_chat_path`; `kilo` is registered as `…/api/gateway/v1` (a path it also serves); and `zai`/`opencode` route through a new **`workers/llm-provider-shim`**, since z.ai's `/api/paas/v4` is inexpressible under the rewrite (`v4` → `v1`, and no `v1` path serves its API). The shim keeps them inside AI Gateway's logging rather than bypassing it, and is hardened as a credential-forwarding proxy: allowlisted destinations, fail-closed secret, opaque rejections, and refused upstream redirects (Workers' `fetch` replays `Authorization` cross-origin). This also retired a misdiagnosis that had disabled both NVIDIA DeepSeek routes as NVIDIA-side entitlement gating; they were failing for the same path reason and are re-enabled. Because the behaviour is undocumented and unobservable offline, `tests/live/test_ai_gateway_contract.py` probes the real gateway weekly from `contracts.yml`, with a canary that fails if Cloudflare ever starts honouring the registered path.  **Lane registry + throughput reconciliation (2026-09-03):** three defects kept the producer lanes from filling quota. (1) `INGRESS_PURPOSE_RESERVATIONS` reserved capacity under keys no client sends (`topic-tags`, `moments`) against real purposes `topic-tags:tagger`/`:prelabeler`/`r6-moments`/`r6-judge`; because admission subtracts every *other* purpose's reservation from a job's usable headroom, those two unreachable keys withheld 10,000 of 30,000 daily ingress write units from every real lane while being unusable by the lanes they named, and four research purposes had no entry at all. Replaced by a canonical `llm_lanes` block in `config/site_config.yml` keyed by exact purpose, compiled to the Worker's `ingress_reservations.json` by `scripts/compile_llm_lanes.py` and drift-checked at deploy; an unregistered purpose is now rejected (`purpose_not_registered`) rather than absorbed, and a sub-purpose does not inherit its prefix's budget. (2) Model choice was split between config (`tagging`/`moments`) and Python constants (chapters, tournament, R5 benchmark); all now resolve from that one block, values unchanged so no recipe hash or artifact is affected, with the recipe-affecting strings pinned in `tests/test_llm_lanes.py`. (3) Throughput: the binding constraint is the shared 100,000/day DO row-write budget, not the 50-subrequest ceiling — `MAX_BUNDLE_JOBS` 4→8 would project 114% of it — so `MAX_BUNDLES_PER_UTC_DAY` goes 1,000→1,400 and `MAX_INGRESS_WRITE_UNITS_PER_UTC_DAY` 30,000→24,000 (ingress was admitting 12,000/day against a 4,000/day drain, growing backlog with write budget that could fund dispatch), lifting the dispatch ceiling 4,000→5,600 calls/day at 69% of the write ceiling. Completes Phase 4 call-site batching for `tournament.py`/`r5_benchmark.py` via a shared run-scoped `PerModelBatchingBackends`, removes the tournament's hard two-sample clamp (~32 jobs/day), makes a failed submission exit non-zero instead of 0, and gives the lane workflow steps a step-level timeout so a 180-minute overrun fails red instead of being cancelled grey with nothing persisted — which `tag.yml` hit on eight consecutive scheduled runs, 2026-08-26 to 09-02. See review/44 "Lane registry and throughput reconciliation (2026-09-03)". **Gemini free-tier hard input ceiling + a silently-deferred `/remedy` path (2026-09-04):** live-tested against the real Gemini API — `tpm` on the free tier is a hard per-request cap with no burst room above it (a single request over the usable window fails outright regardless of idle time), and the real usable ceiling can sit well below both `tpm` and the model's advertised context window (confirmed on an otherwise-idle model: ~125,000 actual vs. the `250000` both config and Google's own quota error report); NVIDIA's free tier, by contrast, accepted a real request ~3x its configured `tpm` outright, so this is provider-specific, not a blanket scheduler rule. `LLMRoute` gains an opt-in `hard_input_ceiling` (`citypods/compute/llm_policy.py`), set only on the 14 Gemini/Gemma routes (`config/provider_limits.yml`; conservative interim values pending per-model calibration), enforced in `select_route` and in the Cloudflare Worker's token-bucket pacing (`workers/llm-dispatch-v2/src/pacing.js`, previously assumed every route could burst 5 windows deep). `COUNCIL_MOMENT_MODELS`/the `chapter-locator` lane gain `deepseek/deepseek-v4-pro` + `moonshotai/kimi-k3` (free NVIDIA routes, no hard cap) as overflow. Separately, `citypods/audit_remedy.py`'s `/remedy`-comment classification had no `purpose` set, so a capacity miss silently persisted a deferred handle for the unrelated `llm-deferred-sweep` cron to retry hours later, disconnected from the original request — fixed with an explicit `purpose` + immediate `discard_deferred` on a capacity miss, plus a token-budget cap on its evidence bundle. Mistral's `mistral-large-2512` (`403` live) and NVIDIA's `nemotron-3-ultra-550b-a55b` route (`404` live) are both flagged, not fixed, here. See CHANGELOG's matching entry for full detail. **Initiative 20 — endpoint characterization & failure-class-aware backoff (review/45, 2026-09-08; Shipped in PRs #1617–#1622, 2026-09-09):** generalizes that one-off live Gemini test into a repeatable loop across all 69 routes. The Worker previously collapsed every provider 429 into one "we went too fast" response — a route penalty plus `MAX_429_RETRIES=1`, after which the job was **failed**, the only transient-looking status that destroys work (402/5xx/upstream-400 all requeue). Across a catalog that is mostly free tiers and free-router aggregators, a large share of 429s are the provider's own pool saturating, unrelated to our rate. Initiative 20 adds a nine-value failure taxonomy (`own_rpm`/`own_rpd`/`own_tpm`/`upstream_capacity`/`gateway_limit`/`payment_required`/`request_defect`/`server_error`/`unknown_429`) in a shared signature table duplicated across `workers/llm-dispatch-v2/src/classify.js` and `citypods/compute/llm_failure_class.py` with a drift-guard test; a live probe harness (`citypods/llm_rate_probe.py`, dry-run by default, capped, free-routes-only) that measures enforced RPM, burst capacity, real input ceilings, and actual recovery timing versus advertised `Retry-After`; per-class route penalties (a daily-quota 429 blocks to the provider's next zoned midnight instead of 60s; a token-quota 429 zeroes the token bucket; an `upstream_capacity` 429 takes a short escalating cooldown and accrues **no** `buffer_seconds` or `throttle_streak`); a terminal 429 that **requeues instead of failing**; direct-transport parity with 10-attempt sibling route capacity retry; and a bounded `(utc_day, route_id, failure_class)` counter exposed through the existing `/v2/stats`. Shipped in PRs #1617–#1622 per review/45 §20.11. **Throughput review (2026-09-23, [PR #1831](https://github.com/BashfulBits/city-meeting-podcasts/pull/1831)):** live `/v2/stats?detail=1`, AI Gateway logs, and 1,727 paired B2 payload/result samples showed ~1,000–2,000 calls/day against the ~5,600/day write-bounded ceiling, with Gemma, Flash Lite, and NVIDIA's Nemotron capacity idle. Causes and fixes: the admission-time call-duration allowance left 5s of each 25s window usable (window now 30s, allowance 2s — the window bounds call *starts* only); a never-decreasing `margin_tokens` reservation floor made every Gemma job reserve more than its route's TPM (replaced by a bounded window of recent input-token ratios and output sizes, plus settle-to-actual on success); a static chars/4 estimate compared against provider-unit ceilings (new per-route `input_token_ratio`, applied in `select_route` and the Worker); oversized queue-head jobs blocking a ceiling-bound model (bounded `MAX_CANDIDATE_LOOKAHEAD` read, calibrated per-job check); 404/410 failing jobs while the retired route kept full capacity (`route_unavailable` requeues and stands the route down); and NVIDIA's slow Gemma leg holding the shared concurrency Nemotron needs (paused). NVIDIA's retired DeepSeek models are replaced by `deepseek-v4.1-flash`, which serves three pools from one ledger via the new `also_serves` route field. **Pre-labeler sizing + shadow evaluator ([PR #1832](https://github.com/BashfulBits/city-meeting-podcasts/pull/1832)):** pre-labeler batches are sized to the highest-quota live Gemma route (≤8,333 raw tokens; scaled input + output budget within one minute of its TPM), the lane budget rises to 2,000 jobs/day, and a gemma-4-26b shadow evaluator (`topic-tags:prelabeler-shadow`, audit-only, no reservation) assesses the same subjects; human reviews are mirrored into its own calibration row through the tag's truth, and the weekly digest compares evaluators, so its precision is measured before it is ever considered as a 31b backup. The tags completion cache now treats owed evaluator work as dirty, which the backfill needed and which also unblocks production re-evaluation after a pre-labeler model/schema change. **Write budget re-derived (2026-09-23):** the account's Durable Object row-write budget, not provider capacity, is the binding limit. Measured billed rows (`workers/llm-dispatch-v2/bench/rows-written/`, `src/write_budget.js`) are ~45–60 per completed job, so the Worker now caps dispatch leases per day (`MAX_LEASES_PER_UTC_DAY`), ingress fell to 5,800 units/day, lanes were rescaled, and `validateConfig` refuses caps whose worst case exceeds 90,000 rows — ~1,300 LLM jobs/day end to end. The next lever is fewer billed rows per job (redundant job indexes, per-attempt bookkeeping) or Workers Paid. Still open and a maintainer decision: letting `chapter-agenda` spill onto Flash Lite (its model list is part of its recipe hash). **DO row-write reductions (2026-09-23):** the Free plan's 100,000 billed rows/day (every index entry and trigger write counts) capped throughput at ~1,300 jobs/day at a measured 44.3 billed rows per completed job (`bench/rows-written`, workerd). Tier 1 ([PR #1838](https://github.com/BashfulBits/city-meeting-podcasts/pull/1838), shipped) dropped three unused `jobs` indexes and the non-terminal `updated_at` bump (→ 30.3). Tier 2 ([PR #1840](https://github.com/BashfulBits/city-meeting-podcasts/pull/1840)) makes `job_models` a clustered `WITHOUT ROWID` table with a unique `(job_id, model)` index, drops `idx_attempts_created` (attempts pruned by rowid), samples calibration 1-in-4 once a 32-sample window is full, and folds same-row bookkeeping writes into single statements (→ 25.3). Tier 3 ([PR #1842](https://github.com/BashfulBits/city-meeting-podcasts/pull/1842), shipped) retires a completed job by consumption rather than age — the client deletes its B2 objects only after persisting the result, and `/v2/jobs:retire-batch` deletes the row only while it is still `completed` with the same `result_key` — and replaces the three queued-count triggers with explicit deltas plus an hourly exact recount (→ 21.3). Tier 4 ([PR #1843](https://github.com/BashfulBits/city-meeting-podcasts/pull/1843)) writes each route/provider pacing ledger once per claim and folds same-route successes into one settlement per `completeBatch` (non-success writes flush first, preserving per-job order), and makes `bundles` `WITHOUT ROWID` with a bundle deleted when its last job settles (→ ~20, more when a bundle puts several jobs on one route). Larger bundles (P2) were left unchanged: bundle size is bounded by the 50-subrequest ceiling it shares with cleanup, not by rows. The remaining options and their trade-offs are tracked in [#1844](https://github.com/BashfulBits/city-meeting-podcasts/issues/1844). **Tier 5 (#1844, 2026-10-07), one measured PR per step, ledger in `bench/rows-written/README.md`:** (1) `job_models` drops its `(job_id, model)` index; jobs record their queue keys in `queue_models` and unindex by primary key (21.58 → 20.58 rows/job at one model, 27.18 → 24.18 at three); (2) an unchanged idle claim outcome is persisted every ten minutes instead of every tick (idle tick 2 → 0.2 rows, ~2,600 rows/day saved); (3) the executor stops calling `attemptStarted` before each provider call: the claim and granted 429 retries count attempts in rows they already write, and the executor fences on the claimed lease deadline (20.58 → 17.58 rows/job); (4) per-attempt `attempts` rows give way to per-day `attempt_usage` cells (one per lane and route per completion) and an `attempt_outcome` log line for failures (18.62 → 16.40 rows/job including retention); (5) the `bundles` table moves into the scheduler row and each transaction's scheduler changes ride on its accounting write (16.40 → 15.40). Net: 22.6 → 15.4 billed rows per first-try one-model job, ~4,000 → ~5,800 jobs/day at the 90k safe stop before retries. **P5 + P6 (#1844, 2026-11-28, Implemented):** the review/57 recovery telemetry had put the idle tick back at 1 row (1,440/day); idle recovery checks are now held in memory and persisted with the claim outcome every ten minutes (1 → 0.15 rows/tick), and a `failed` job is retired by consumption after the sweep records its failure marker (3.2 → 1.05 rows per failed job; `/v2/jobs:retire-batch` accepts `{id, state: "failed", payload_key}`). First-try one-model jobs measure 16.35 rows (unchanged by design; 15.4 on 2026-10-07 before later features), a failed job 20.5 (was 22.65); `ROWS_PER_LEASE_WORST` (23) and `ROWS_PER_CLEANUP_JOB` (6) are worst-case reserves that remain at or above the measured worst paths, so they stay. P4/P7/P8/P9 stay open. |
| **R10 DO row-efficiency follow-up** | maintainer-directed | **Shipped** (#2558, 2026-10-30; cutover run, ingress limits raised in #2606) | [review/57](57-llm-dispatch-row-efficiency.md): packed scheduler state with a guarded paused cutover and rollback; replay halves mean writes per cron at a modest read increase. The production cutover has run (operator runbook in the review). |
| **LLM pipeline throughput balance** | maintainer-directed | **L3 — implemented and deployed 2026-11-13 (WP1a to WP6b, WP8, WP8a, WP9; #2653 to #2661, #2665, #2666); WP7 slow-route 780 s shipped in #2690 (2026-11-14); the stale-recipe locator backfill was dropped (review/58 §12.3). First reading: slot productivity 60%, idle hold 23%, failed attempts 10%** | [`review/58`](58-llm-pipeline-throughput-balance.md) · [evidence](evidence/2026-11-11-llm-pipeline-throughput.md): 58% of held dispatcher slot-time waits for a bundle's slowest call and 22% runs to the 720 s timeout; results are collected about three times a day. Proposes early slot release, per-route response timeouts, a route health ladder, an hourly sweep and per-lane funnel telemetry (WP1a–WP9). **WP1a:** Worker `scheduled_claim` / `bundle_completed` logs merged (#2654) and deployed. **WP1b:** producer funnel telemetry and `/admin/status` lane table merged (#2657). **WP2:** per-route response timeouts merged (#2660) and deployed; Gemma timeouts now end at 240 s. **WP3b:** route health ladder merged (#2661) and deployed. **WP3a/WP3c:** JEV and the two BeatAPI GLM routes stood down (`rpd: 0`, `yields_to` removed) and the JEV 400s diagnosed as BeatAPI withdrawing the free model, merged (#2658). **WP5:** hourly deferred sweep with a 45-minute budget merged (#2653). **WP6a:** producer fixes (lease-busy skip, locator timeout, tags every 4 h) merged (#2655). **WP8/WP8a:** locator packets of 76,001 to 500,000 estimated tokens route to MiniMax M3.1 Flash, larger ones are held as deferred (GH#2651) and V4.1 left the locator lane, merged (#2656) and deployed; the input-size probe admitted 941,663 provider tokens and was rejected at a 709,545-estimate packet. **2026-11-19 follow-up:** a re-probe admitted 1,034,675 provider tokens, so the MiniMax ceiling is 1,034,675 and the locator overflow cap is derived from the route (650,738 estimated); NVIDIA `tpm` removed (none exists), retired NVIDIA V4.1 route removed, capacity refusals (incl. 529) retry without spending the job budget. **WP9:** Gemini Decision 1 replaced JEV as `judge:anchor` in the same shadow state, merged (#2659) and deployed (canonical in [review/49](49-judge-consensus-admission.md)). **WP4:** early slot release merged (#2666) and deployed. **WP6b:** Worker-cron producer trigger merged (#2665), deployed and firing. Note: live `/v2/stats` on 2026-11-11 reports packed state as the authority, so the R10 row above ("dormant", "cutover pending") is out of date; correct it against the operator record. **GH#2651 split design (2026-11-29):** [`review/65`](65-locator-split-packet-design.md) recommends time-window parts (full agenda each, global unit ids, 300 s overlap, deterministic merge into the existing locator schema, no schema or `LOCATOR_ROUTING_VERSION` change; split key only in part recipes) for packets above the route-derived cap (650,738 estimated; 1 to 7 of 716 packets remain over, exact recount needs a maintainer-side build). Design approved 2026-11-29 (L2); **PR 1 (Refs #2651)** adds the pure split/merge module `citypods/chapter_locator_split.py`, the read-only `scripts/locator_split_recount.py` (exact counts await a maintainer-side run: needs state tree + public CDN URL), and a default-off `split` recipe key; no stage uses them and no routing-version bump. Queue check: part jobs need no queue/Worker change (jobs are keyed by recipe hash); the stage's single-recipe episode bookkeeping is PR 4 work. **PR 2 (Refs #2651, stacked on PR 1):** offline evaluation harness `scripts/eval_locator_split.py` (arms U/S2/S3/S2-600, merge of raw part responses, section 8 scorer and pass bar), synthetic-data tests only. **PR 3 (Refs #2651, stacked on PR 2):** default-off producer wiring, enqueue only: the stage's over-cap branch plans split parts and submits each as its own job (`citypods/chapter_locator_split_stage.py`); **PR 4 (Refs #2651, stacked on PR 3):** merge on completion (validate each part, deterministic merge, finalize through the existing path; invalid part re-sent once). **Evaluation ran 2026-11-30 and failed the pass bar** (validity 11/12, 11/12, 10/12; S2 recall 74.3% vs 65.1% unsplit with a 95% interval of -21.7 to +38.9; false anchors 12 to 16% vs 1%; seam recall 33%), see review/65 section 12. **Decision: will not implement for now**; code stays merged default-off, no packet has exceeded the 1M context of MiniMax or Nemotron Ultra; #2651 closed. **2026-12-12 iteration (review/65 §13.6–13.11, eval only, nothing wired on):** tolerant per-part parse plus a double-coverage split (D4) and one bundled veto judge per meeting (NONE escape) reach 83.5% recall on the 12-meeting cohort against 78.9% unsplit and 81.7% D4 alone, at 14.6% false anchors; judging singletons too loses recall, and a GLM 5.3 flash chat judge ties the decisions endpoint. Strict two-part agreement (keep only anchors two overlapping parts both reported) was then measured offline and is unusable: 18.3% recall on D4 and 1.8% on S4, and its own wrong-anchor share is 16.7%. A false-anchor profile (`evals/chapter-locator/manual-review-v2/analyze_false_anchors.py`) shows the 20% wrong-anchor share is not a split artifact (unsplit U is 20.4%): of D4's 23, 10 sit on a published chapter start with the wrong agenda item and 12 mark items with no published chapter (review/65 §13.12). **2026-12-13 (PR #3230):** `locator_split_enabled()` is now **default ON** (`SCORED_CEILING = 191,294`), `nvidia/nemotron-3-ultra-550b-a55b:free` is re-enabled and pooled in `chapter-locator` up to `NEMOTRON_TIMEOUT_SAFE_INPUT_TOKENS = 200,000` (preserving recipe hashes), and 0-anchor split parts undergo one-shot cross-model verification (`review/65` §13.18–§13.19). |
| **Streamed long replies on time-out-prone LLM routes** | maintainer-directed | **Phase 1 shipped 2026-12-22 (#3452), enabled on the BeatAPI DeepSeek and GLM routes; production acceptance (CPU, 64k end to end) being measured. Off-cron caller not built** | [`review/75`](75-streamed-long-replies.md) |
| **Adaptive LLM packing** (all packing lanes and routes) | maintainer-directed | **Phase 1 L3 (outcome record, every eligible route first, split on failure); later phases L2 (keep good answers, controlled sizes, daily tuner). Phase 1 built (#3513): outcome record, every route first, split on failure; chapter titles and audit remedy do not split yet. Phase 2 L3 (§9, #3767): the judge reply schema fix and the answered-items record are built; stopping re-asks is not. Phase 3 built (§10, #3768: valid items, report split into route health and our own flow, 30-day retention); its one-week check is due 2027-01-07. Phase 4 built and switched off (§11, #3769), waiting on the Phase 1 check and judge re-measure. Tracking issue #3766** | [`review/78`](78-adaptive-llm-packing.md) §8; daily health log [`review/79`](79-llm-dispatch-health-and-update-log.md) |
| **Open-weight decision model evaluation** | maintainer-directed | **L1 — plan approved 2026-11-17; Phases 0 to 3 done; Phase 4 decision memo written (review/60 §9: Karpo 9B FP8 on an L4 is the recommended Perplexity fallback; Gemma-family Karpo 31B/12B the independent voice); the `gemma` family relabel shipped (#2730); builds on review/59 (merged, #2695)** | [`review/60`](60-open-weight-decision-model-evaluation.md) §9 |
| **Decision-model tagger & pre-filter evaluation** | [#2675](https://github.com/BashfulBits/city-meeting-podcasts/issues/2675) | **Evaluated offline (2026-11-28) — standalone rejected; pre-filter promising** | [`evals/decision-tagger/`](../evals/decision-tagger/README.md) · OpenRouter `pplx-decider-v1.3:free` and `pplx-decider-flash-v1.3:free` on 30 chapters × 38 tags: match/beat raw tagger precision at equal recall (`0.650`/`0.639` vs `0.365`), but fail the `>=95%` span-recovery gate (`8.6%`/`14.6%` via `/api/alpha/extractions`), so standalone adoption is rejected. As a pre-filter shortlist (`p>=0.05` / `p>=0.10`), narrows 38 tags to `7.7` (~80% reduction) at `98–100%` gold recall. |
| **Semantic embedding search evaluation** | [#2705](https://github.com/BashfulBits/city-meeting-podcasts/issues/2705) | **Evaluated offline (2026-11-29) — `@cf/google/embeddinggemma-2` recommended for neuron efficiency & shard fit (`@cf/baai/bge-m3` quality runner-up)** | [`evals/embedding-search/`](../evals/embedding-search/README.md) · [`review/13`](13-per-meeting-pages-and-search.md#semantic-search-model-selection-2705-2026-11-29) · All 6 Cloudflare Workers AI embedding models + `gemini-embedding-2` vs BM25 (`0.9445` NDCG@10) on 60 chapters / 24 queries: `@cf/google/embeddinggemma-2` (`0.9433` at `768d`, `0.9269` at `256d`, `100%` R@10, `0.4278` cross-city overlap@3) uses 7×–120× fewer neurons than alternatives (`~$1.06` / ~10 days free tier for 625M tokens) and fits ~6,030 `256d int8` vectors per 1 MB shard. `@cf/baai/bge-m3` scores highest (`0.9685` NDCG@10) at 7× neuron cost (`$0.012/1M`); `bge-*-en-v1.5` (512-tok truncation, 12×–120× cost), `qwen3-embedding-0.6b` (`0.8915`/`0.9188`, 7× cost, `batch_size<=2`), and `gemini-embedding-2` (`0.5597`, 30k TPM) trail. |
| **Provider catalog reconciliation** | new | **Active L3: automatic new-route input discovery shipped (#2445); route-addition input-evidence projection remains open (#2271); evidence-gated removal activation is in progress (#2274).** | [`review/48`](48-provider-catalog-reconciliation.md) · Open catalog decision issues offer add / ignore / remove checkboxes only for actionable routes (testing candidates appear in an informational Measuring block without checkboxes), close when cleared, rotate after 14 days or 20 comments without reopening closed threads, and hand off full run state via `provider-catalog-state-<run_id>` workflow artifacts (review/48 addendum 2026-12-03); `/apply` adds routes without lane edits or provider drains (review/48 addendum 2026-11-19). Slice 1–4, new-route discovery/report/retry and its automatic weekly activation are shipped (#2169, #2182, #2189, #2191, #2193, #2201, #2275, #2281, #2445). Weekly input discovery requires a new free route, reachability, structured-output support and AA strictly above GPT-OSS-120B. Input evidence alone is required for route addition; output/combined probing is diagnostic. The addition PR must carry authenticated input evidence and distinguish provider claims from measured counts/estimates. Recovery evidence is accepted (#2220); the #2274 change will prepare reviewed removal PRs only after fresh catalog and exact-account confirmation, under the shared writer lock. The Groq configured-route pilot remains operational follow-up (#2221). Configured-route input/output cap re-measurement in the weekly drained run is implemented as review/54 §8.14 (approved L3 2026-11-21: one-session raises, two-day reductions with a producer-review issue; first live run is the next Monday weekly run, which supersedes the #2221 pilot); the rest of review/54 stays Deferred under #2264. No direct config merge or deployment.
| **DO row-read budget guard** | new | **L3 — optimization ready; billing alarm awaits source** | [`review/47`](47-do-row-read-budget.md) |
| **Judge-consensus admission (JEV anchor judge, route leagues, blind audit)** | new | **L3 by phase (P0 shipped; P1–P4 shipped, shadow running; P6 L2)** | [`review/49`](49-judge-consensus-admission.md) · replaces the human tag/moment review gates with multi-judge consensus, automatic route leagues and a capped ≤10-minute blind audit; capacity worked to 500 episodes/day under the 100k DO-row limit; [dated 800-meeting capacity evidence](evidence/2026-10-02-llm-800-meeting-capacity.md) with pinned locator accounting (not deployed). **P0 per-verb backlog trend: PR1 module implemented (GH#1968); PR2 workflow shipped in [PR #1983](https://github.com/BashfulBits/city-meeting-podcasts/pull/1983) (GH#1969), live Actions acceptance passed: [`review/50`](50-p0-llm-verb-backlog-trend.md)**; **P1–P5 and P7 (JEV transport, shadow judging of tags and moments, adjudication, audit, calibration, graduation, R5/R6 retirement) are L3 in [`review/53`](53-judge-stack-tags-and-moments.md)**; P6 leagues stay L2. **2026-12-23:** graduation (PR8 tags, PR9 moments) is not built; both stay in shadow; tracked in [GH#3467](https://github.com/BashfulBits/city-meeting-podcasts/issues/3467). **2026-12-27:** Kimi K3.2 Flash added to the `secondary` sibling pool, in shadow (review/58) |
| **Cross-provider agenda & history network** (was: Legistar calendar provider) | new | **L3 for Parts A/B/D; Part C design-complete (JSON API + two live portals verified 2026-07-12), awaiting a catalog city on OneMeeting** · **ROADMAP R11 — number out of table-position on purpose; sequenced third, right after R10** | [`review/15`](15-legistar-catalog-provider.md) · re-scoped from Granicus/Legistar-only into three goals (HTML/portal agenda URLs, PDF agenda URLs, extended meeting history). **Implementation decision (maintainer-confirmed 2026-07-13):** the Granicus adapter becomes archive-first (`ViewPublisher.php`, not capped RSS); a verified Legistar calendar is a composition/backfill source for missing video rows and durable agenda-only records, never a guessed replacement. Phase 1 is [PR #906](https://github.com/BashfulBits/city-meeting-podcasts/pull/906) for [#903](https://github.com/BashfulBits/city-meeting-podcasts/issues/903); Phase 2 [#904](https://github.com/BashfulBits/city-meeting-podcasts/issues/904) retains no-video rows in a separate append-only calendar catalog and renders them outside RSS; Phase 3 [#905](https://github.com/BashfulBits/city-meeting-podcasts/issues/905) gives Swagit first-party agenda/minutes parsing rather than a Granicus-archive substitution. Granicus directly markets three parallel agenda products (Legistar, OneMeeting, Agenda PE) any of which may apply to a Granicus- or Swagit-primary city, plus CivicClerk cross-referencing for CivicPlus cities. **Appendix P (added 2026-07-12, extended to exhaustive same day)** censuses the wider vendor landscape — IQM2/NovusAGENDA (Granicus sunset 2027-09-30: migration tripwires, not build targets), CivicEngage Agenda Center, Municode Meetings, BoardDocs, CivicWeb, eScribe, AgendaQuick (confirmed Swagit hook), SIRE, ClerkBase, BoardBook (TASB — most TX-relevant), Simbli, Catalis, Streamline, independent video hosts (Cablecast, TelVue, Viebit, BoxCast, Open.Media, Castus, PEG Central, IBM Video), a dedicated YouTube analysis (no separate government platform exists — ordinary government channels; Data-API metadata path recorded, media-download decision deliberately deferred), and the unstructured CMS-tier long tail — with URL patterns + verification status per platform. Feeds R3 |
| **LLM backend** (new, Infra) | new | **Shipped** (#919, 2026-07-13) · **ROADMAP R2** | [`review/27`](27-llm-backend-and-provider-routing.md) · LiteLLM owns provider translation and response normalization; direct routes return `JobResult`, while rate-limited routes enqueue through R10 and return `JobHandle` for later reconciliation; Mistral dispatch integration, provider choice, budget-aware reconciliation, and the H13 `tag`/`summarize`/`soundbite-select` verbs are implemented; R5/R6 remain its first feature consumers. Deferred recovery now repairs the advisory index, consumes a bounded terminal feed, and provides explicit stuck chapter-agenda reconciliation that cancels only confirmed remote jobs while retaining in-flight or unsupported handles. |
| **LLM quality tournament & champion routing** (new, Infra) | new | **Retired** (review/53 PR11a, #2498): shipped in [PR #1186](https://github.com/BashfulBits/city-meeting-podcasts/pull/1186), then replaced by judge consensus (review/49/53) | [`review/34`](34-llm-quality-tournament-champion-routing.md) · weekly per-verb pairwise tournament and a strict `>60%` challenger ticket. A trusted decision opens a scoped route-configuration PR; it never changes production directly or auto-merges. A merged retained-catalog choice starts resumable, recipe-driven bounded backfill without a pipeline-version bump. Complementary to review/35's per-candidate matrix. |
| **Reusable LLM confidence calibration & human review** (new, Infra) | new | **Implemented** (shipped as part of R5) · design write-up 2026-07-17 | [`review/35`](35-llm-confidence-calibration-human-review.md) · `citypods/llm_evaluation.py` — a sparse admission matrix keyed by feature/route/prompt-version/taxonomy-version/label/scope, self-calibrating from weekly human ground-truth review; decides whether *one candidate* at its own reported confidence is trustworthy. Only applies to verbs with a discrete, recurring label (tags, future classification); does not generalize to freeform text (summaries). Currently wired only to R5's tagging config — generalizing the `StageContext`/CLI/workflow integration for a second consumer is open follow-up work |
| **LLM-assisted city/agenda-source discovery** (new, Infra) | new | **Shipped** (#927, 2026-07-15; follow-ups #935) · **ROADMAP R12** | [`review/28`](28-llm-assisted-city-discovery.md) · Tavily search → mode-aware `classify-civic-platforms` → SSRF-gated platform signature plus end-to-end adapter verification → evidence-backed human proposal. Daily new-city processing and weekly/manual auxiliary eligibility use 90-day evidence refresh, skip cities already above the 95% recent-agenda threshold, and retain a quarterly-backfill/recheck state for known no-coverage cities. Research-only findings are assigned by slash command to a canonical unsupported-provider tracker instead of being lost in closed issue traffic. Approval binds to the exact evidence digest and supports approve, reject, recheck, defer, provider assignment, and new-provider creation. **One permission model:** every approved city, auxiliary-source, or provider-backlog change is recreated from fresh main in one automation branch and sent to a maintainer-review PR—never directly to main. The D1-backed Formspark Worker keeps email private and passed its website→GitHub/Discord/Resend production smoke test; Tavily/LiteLLM also passed a live read-only Action smoke. Signed Discord intake, Discussions intake, and idempotent email/Discord/Discussion callbacks are implemented. |
| **Agenda, packet, minutes text, votes, and roster extraction** (new, Infra) | new | **Shipped** (baseline in #920; GH#1092 quality/OCR hardening closed) · **ROADMAP R3** | [`review/29`](29-agenda-text-extraction.md) · [`review/30`](30-minutes-text-votes-rosters.md) · agenda/portal text plus bounded per-item backup-link union are content-addressed sidecars; minutes links fill only missing `links["minutes"]`; deterministic vote and member-roster artifacts preserve evidence/source URLs; GH#1092 adds selective Tesseract/Poppler OCR, conservative admission, chapter eligibility, and consolidated feed-health alerting |
| Static transcript search | #6 | **Shipped** (2026-07-14; `2f76744` + `60998a0`) | [`review/13`](13-per-meeting-pages-and-search.md) Part B · deterministic, cacheable per-source MiniSearch shards; available transcripts and metadata-only unavailable records are indexed with agenda/backup/minutes/vote/roster fields, city/body coverage, progressive filtering, and availability filtering |
| Topic tags / Strong Towns lens | #4 | **Shipped** (unified evaluator overlay in [PR #1186](https://github.com/BashfulBits/city-meeting-podcasts/pull/1186), merged 2026-08-12); the pre-labeler, evaluation matrix and tournament were later retired (review/53 PR11a/PR11b) and LLM tag admission moves to judge consensus (review/49/53, shadow) · **ROADMAP R5** | [`review/14`](14-topic-tags-strong-towns-lens.md) and [`review/42`](42-unified-tag-calibration-and-evaluator-overlay.md) · 37-source-backed flat tags; deterministic episode/chapter annotations with taxonomy-ordered episode projection; the initial 12/90% tagger gate and later 50/95% independent evaluator overlay share one candidate ledger and weekly review packet. The LLM rollout is chapter-only; deterministic matches remain visible until their qualified overlay can suppress an audited likely-incorrect match without deleting evidence. **2026-07-27 calibration fixes:** real calibration-issue review (GH #1057/#1062/#1068/#1072/#1076) found `zoning-reform` firing on individual rezoning cases and `neighborhood-engagement` firing on hearing-procedure boilerplate — split a new `rezoning` tag out of `zoning-reform` (`config/taxonomy.yml` → `version: 2`) and tightened `neighborhood-engagement`'s description/keywords. Separately, R3's backup-document text was fetched but never fed into either tagger; `episode_tag_inputs()` now includes it, backup-document discovery no longer depends on English keyword matching (validated against real Legistar and Granicus agendas — see [review/29](29-agenda-text-extraction.md) §6a, whose `attribute_links_by_content`/second-hop attribution this implements), and agenda-text preamble before the first chapter title is structurally excluded from tagging input. Also fixed the `LLM Tag Calibration Ingest`/`ASR Quality Ingest` workflows, which had been failing every run on an `actions/checkout` `token: ""` bug. `TAGGER_VERSION` → `"2"`. |
| **Per-agenda-item cards, auto-summaries, soundbites** (#3/GH#155, #2, #15/GH#156) | — | **Shipped as calibrated moments** ([PR #1271](https://github.com/BashfulBits/city-meeting-podcasts/pull/1271), merged 2026-08-22): grounded summary points, pull quotes/soundbites and video clips, rolled out to council meetings; the human-calibration path was retired (review/53 PR10b) and admission moves to judge consensus (shadow). Per-agenda-item card scaffolding stays deferred per review/36 Part 2 · **ROADMAP R6** | [`review/36`](36-llm-first-cards-summaries-soundbites.md) · grounded R6 candidates, durable human/judge calibration, shareable video clips, and publication surfaces are implemented; staged reprocessing backfills existing records gradually. |
| **Speaker diarization + minimal attendee extraction + per-speaker pages** | #7, #14, [#1274](https://github.com/BashfulBits/city-meeting-podcasts/issues/1274) | **Merged; rollout gated** (PR #1331, 2026-08-29; engine + naming policy revised 2026-09-06; #1274 closed). Runs as a shadow pilot on Denton City Council; names publish only through the fail-closed identity gate · **ROADMAP R7** | [`review/31`](31-speaker-diarization-attendee-extraction.md) · native diarization shares the versioned `speakers_*` artifact family with provider output (provider source takes precedence), preserves transcript text, and projects qualified identity assignments into PR #1271 pull quotes. Private evidence, registry, and evaluation ledgers are serialized per city/source so concurrent episode work cannot lose a golden turn or calibration row. **Engine (§A.1a, 2026-09-06):** pyannote-audio → `sherpa-onnx` (pyannote-segmentation-3.0) + NeMo TitaNet-Small embeddings, ~4× faster on the free-runner CPUs at matched accuracy, run as an admission-controlled `N×1-thread` worker pool (§A.4). **Naming (§C.4, 2026-09-06):** the flat 30-review/30-day/95%-per-cell publish gate (and its per-cell benchmark precondition) is replaced by `citypods/naming.py` — signals fuse into one candidate per (cluster, name), members always require human confirmation, staff auto-publish once their *signal combination* reaches ≥20 verdicts at ≥95% agreement, everyone else is never named; precision pools globally with a per-city divergence guardrail, is derived from the review ledger rather than stored, and cold start is fail-closed. Official minutes silently confirm, reassign, or remove names only when their roster is parseable. Public speaker pages contain only attributed quotes and source meeting/time links; embeddings, clips, scores, and review history remain private. **PR #1331 hardens the pilot boundary to explicit provider-body prefixes with joint/section-only exclusions and makes a present word-sidecar pointer insufficient unless it contains valid timed words; invalid artifacts route back through alignment or fresh ASR, and completion state is never stamped for invalid output.** |
| **Front-end design cycle, accessibility, and funding link** | #55/#20/#54, #50, #16 | **L3** (2026-07-13) · **ROADMAP R8** | [`review/32`](32-frontend-design-accessibility-funding.md) · confirmed the bare `#N` references aren't real GitHub issue numbers (checked — they resolve to unrelated closed feed-health issues) before designing further. Part A specifies a design **process**, not a prescribed identity (corrected same day, see the doc's own header note): ground the direction in this project's own subject matter, draft 2–3 genuinely distinct options, check each against a real boilerplate-pattern checklist, mock up survivors against real content, let the maintainer choose before any template changes — real current-state gaps (the "accordion" is already an accessible native `<details>`/`<summary>`; audio/video labels are bare text suffixes; subscribe buttons have zero iconography) and hard constraints (Apple's official badge verbatim regardless of direction; icon-only controls never acceptable) are fixed regardless of which direction wins. Accessibility gaps found by reading the markup, not generic advice: no `aria-live` on three dynamic updates (search count, play state, copy-RSS feedback), no skip link — plus computed (not eyeballed) contrast ratios for the existing muted-text color in both themes, both passing AA. **Funding platform decided (same day):** split by audience across two surfaces — GitHub Discussions for dev/API support, Ko-fi + Discord (native first-party role-sync, unlike GitHub Sponsors which has no official Discord integration) for sponsors/community/feedback — pointed at from a new self-hosted `/support/` page rather than a third-party link-in-bio tool; `<podcast:funding>` defaults every city's feed to that page's URL via a new site-wide config default. GitHub→Discord activity updates are a native zero-code webhook; a scheduled roadmap-digest bot is flagged as a real future item, not designed here. **Part A also gains a Substack forward-look**: a future subdomain-hosted newsletter/digest layer (confirmed one-time $50 mapping fee) means whichever visual direction is chosen should stay reproducible within Substack's own customization surface |
| Joint-meeting participant discovery in search/browse | #2018 (R8 follow-up) | **L3** (2026-11-29) · **ROADMAP R8** | [`review/63`](63-joint-meeting-participant-discovery.md) · explicit append-only participant-membership ledger (`config/joint-participants/<source_key>.jsonl`) kept separate from the official label and canonical page owner; `participants`/`official_label` search fields, schema 3→4, cache 4→5, one result per UID; UIDs/audio/raw records/feed URLs untouched; 6 PR-sized steps; maintainer decisions D1–D5 resolved 2026-11-29 (selector lint a separate later follow-up, filter-only additive matching). **Step 1 (schema/loader/validator, empty ledger dir) in PR #2877; step 2 (search document `participants`/`official_label`, schema 3→4, cache 4→5, hash inputs, manifest facets; inert while the ledger is empty) in PR `feat/2018-search-participants`**; seed rows (step 3: no row verifiable offline, candidates in review/63 §9.1, PR `feat/2018-seed-ledger`) ; step 4 (existing search page body filter matches participants, additive) in PR `feat/2018-search-filter`, step 5 (participant text line) in PR `feat/2018-search-presentation`; the broader R8 redesign is not required for these two minimal changes |
| Durable provider-failure classification feed | new (absorbs closed GH#379) | L1 · **deprioritized below R6/R7 (diarization)/R8 (2026-07-12)** | §5.1 · append-friendly episode/source failure events with stable categories, terminal-vs-transient state, first/last seen, and references to existing provider telemetry; `/admin/status` is the first reader, with Phase-R query surfaces consuming it later. **Why lower priority:** the safety-critical part already shipped as H16 PR3 (withholding empty/broken media, redacted evidence, weekly digest); what's left here is an observability/trust *presentation* layer on data that's already being captured safely — valuable, but nothing user-facing breaks by deferring it |
| Hosted-runner infrastructure failure monitoring + pinned-runtime fallback | new (Infra) | L1 · **deprioritized below R6/R7 (diarization)/R8 (2026-07-12)** | Track ASR/audio/other long-running GitHub Actions failures whose root cause is hosted-runner infrastructure (`exit 143` without the graceful-yield marker, lost runner communication, missing per-step logs, similar non-deterministic runner shutdowns). If those failures continue at a material rate after H14b/H14c/H19 stabilize the worker mix, promote a repo-owned pinned container runtime for the affected workflow(s) so the execution environment is versioned like the Python/ffmpeg/model inputs instead of relying on `ubuntu-latest`. This is reliability/reproducibility follow-up, not an automatic scope promotion over the external-worker path. **Why lower priority:** this is an evidence-gated watch item with no GitHub issue behind it — there's nothing to build until a `run_history.jsonl`/exit-143 telemetry check confirms the trigger has actually fired, which hasn't been done |
| Runtime/dependency maintenance automation | umbrella [GH#804](https://github.com/BashfulBits/city-meeting-podcasts/issues/804) | L3 | **Shipped** (2026-08-23) — **ROADMAP R9** · normative contract in [`review/22`](22-dependency-and-reproducibility-policy.md): compiled **version-pinned** Python `constraints/*.txt` (single source of truth for CI, the GHCR runner image, **and** the Modal/Beam worker images) with `lock.yml` + a `ci.yml` drift gate; all third-party Actions SHA-pinned ([GH#734](https://github.com/BashfulBits/city-meeting-podcasts/issues/734), closed); HF model revisions pinned ([GH#498](https://github.com/BashfulBits/city-meeting-podcasts/issues/498), closed) and shared canonically in `citypods.asr`; `.github/renovate.json5` two-lane flow (hygiene auto-PRs; a Dashboard-approval gate + **per-source** `dep-bump-smoke` for output-affecting bumps); `scripts/check_dependency_policy.py` CI guard enforcing 100% dependency coverage across Python and Worker runtimes; self-built checksum-pinned FFmpeg build/vendor workflow (`.github/workflows/build-ffmpeg.yml`) whose single pin lives in `constraints/ffmpeg.env` and whose Ubuntu apt pins live in `constraints/ubuntu-noble-apt.txt`, both Renovate-tracked. CI validator install hardening (2026-10-02): verified Renovate pin, reviewed hygiene updates, and npm failure diagnostics; see `review/22` §CI validator tooling. Python lanes + Renovate lock tracking (2026-10-12, PRs #2292–#2301): workflow Pythons read from `.python-version` / `.github/python/asr/.python-version` with the `python-compat.yml` lane gate; per-lane generated `constraints/*.in` so Renovate's pip-compile manager tracks each lock (LLM stack automerged at latest, GitHub+OSV security PRs in every lane, Python and full lock refresh behind Dashboard approval); see `review/22` §Python versions and lanes. |
| **System architecture evolution & refactoring** (umbrella) | new | **L3 dev-ready per workstream** (detailed 2026-09-04; reconciled against `main` and extended with Initiative 20 on 2026-09-08) | [`review/45`](45-system-architecture-evolution-and-refactoring.md) · Architectural program of 20 initiatives plus state-store partitioning (§2) and v1 retirement (§3), each individually L3 dev-ready — exact file/function references, algorithms, schemas, and test names grounded in the current codebase, not a design-discovery placeholder. Not an adopted sprint schedule: §5 sets the dependency order, and a handful of destructive/irreversible steps (the state-generation pointer flip, deployed-Worker deletion and secret removal, the SSRF transport design) still require explicit maintainer sign-off before executing. Review/26 duration normalization and review/34 tournament work are explicitly superseding/owning designs that review/45 points at rather than restates. |

> **Reprioritized 2026-07-12 (maintainer decision): records → managed SQL moves decisively out of Phase R
> and merges with the Interaction-seam idea as one post-1.0 initiative — see the cross-cutting
> "State-store backend + Interaction seam" row in §5.5's table below.** Rationale: review/17 already
> established the DB is a trigger-gated escalation for federated query / a public API / state
> integrity, not a search-quality requirement — [`review/13`](13-per-meeting-pages-and-search.md)'s
> static pages + partitioned client search remain the Phase-R design and are unaffected. The independent
> review/25 architecture review separately proposed a "dynamic edge tier" (Cloudflare Worker + D1 +
> Vectorize + Queues/DO) to serve alerts/API/personalization/scaled-search — features that themselves
> need the same managed-SQL move. Since neither is scoped for 1.0, designing them **together, once,**
> when the trigger fires avoids re-deriving the entity-model schema twice (build the DB, then redesign
> it for the Worker tier) — the same "don't migrate the data twice" logic review/17 already used to keep
> records on B2 instead of routing them through R2 first. This does not add scope to 1.0; it removes an
> ambiguous half-scoped item from the Phase-R table and gives the deferred work an accurate home.
>
> **Same pass: H9 and H20 moved from this table to the Deferred backlog (§4 "Deferred backlog" block /
> §6), not kept in Phase R.** Both are Phase-H-numbered infrastructure items explicitly deferred *from*
> Phase H on 2026-07-10 — their own entries already said "backlog-only" and "background for a future
> re-open." Phase R is the research-tool-surface series that gates 1.0; listing Phase H backlog items in
> that table risked implying they were part of the toward-1.0 series, the same inconsistency the
> records→SQL move above corrects. No content lost — see the Deferred backlog block below for the full
> rationale, unchanged.

### Phase E — Engagement & Distribution (post-1.0) · sketches §5.2

> **First post-1.0 priority (2026-07-12):** a **social syndication bot** (NEW — see §5.2 below) is
> the recommended first thing built after 1.0 ships, ahead of the rest of this table. It rides directly
> on Phase-R's R6 soundbites (#15) and the already-built-but-unwired `clips.extract_clip` service, so it
> is near-zero incremental cost once R6 lands, and it is a growth lever the maintainer wants prioritized.
> **Substack/newsletter stays sequenced after it**, not before, because it depends on the undesigned
> digest-aggregation pipeline (site-news RSS + weekly look-back digest — first three rows below), which
> is real new scope, not a thin publishing step.

| Item | #/GH | Maturity |
|---|---|---|
| **Social syndication bot** | new — §5.2, review/25 §2.4 #13 | L1 · **first post-1.0 priority** |
| Site-news RSS + static digest pages | new (Feature A) | L1 |
| Weekly look-back digest | new (Feature A) | L1 |
| "National highlights" curated reel | new (Feature A) | L1 |
| Substack newsletter channel | #18 (email split) | L1 |
| Topic/region roll-up feeds (pre-generated combos) | #12/#13 | L1 · static, no DB/Worker — see §5.2 for examples and the internal-plumbing rationale |
| OPML export | #17 | L1 |
| Privacy-respecting download analytics | GH#125 | L1 |

### Phase F — Pre-Meeting Foresight (post-1.0) · sketches §5.3
| Item | #/GH | Maturity |
|---|---|---|
| Upcoming-agenda + staff-report scraping | new (Feature B) | L1 |
| Upcoming-meetings `.ics` calendar | #19 | L1 |
| Watchlists + topic alerts | new (R8 extension) | L1 |
| Backup-material (packet) analysis | new (Feature B) | L1 · **a minimal extraction-only slice is pulled forward to ROADMAP R3, gating 1.0** (§5.1); the richer structured/LLM brief stays here, post-1.0 |
| Legistar provider (rich agendas/votes/rosters — InSite API) | #31 | L1 |
| Vote/roll-call extraction (metadata + minutes) | #8 | L1 |
| Attendee extraction (from minutes) | #14 | L1 · **a minimal name-list slice is pulled forward to ROADMAP R7, gating 1.0** (feeds speaker-diarization naming, §5.1); the richer platform-metadata/vote-linked/entity-model form described in §5.3 stays here, post-1.0 |

### Phase C — Co-Creation & AI Audio (furthest horizon) · sketches §5.4
| Item | #/GH | Maturity |
|---|---|---|
| Look-ahead / look-back outlines & drafts | new (Feature C) | L1 |
| AI-generated discussion podcast w/ meeting audio | new (Feature C) | L1 |

### Cross-cutting / ongoing · sketches §5.5
| Item | #/GH | Maturity |
|---|---|---|
| **Committed per-task evaluation coverage** | [GH#1852](https://github.com/BashfulBits/city-meeting-podcasts/issues/1852) | L3 · **in progress** · [inventory](#per-task-llm-evaluation-coverage-gh1852) · `evals/coverage.yml` maps every `llm_lanes` purpose to a committed eval directory or a dated exemption, and `tests/test_eval_coverage.py` fails a lane with neither. Three lanes have no set yet (`topic-tags:tagger`, `r6-moments`, `interactive-classify`) and three are partial (`chapter-locator`, the three `judge:*` roles, `remedy:p3`); `chapter-agenda` is complete. No shared runner and no new eval set in this change. |
| **Deferred Decision API batches (Karpo on Cloud Run)** | [GH#2960](https://github.com/BashfulBits/city-meeting-podcasts/issues/2960) (Infra) | **Deployed; shadow sample ended 2026-12-30** ([review/59](59-deferred-decision-batches.md#shadow-sample-ended-and-cost-review-2026-12-30)). Karpo 9B/12B FP8 run as `us-east4` L4 Delayed Jobs with Run:ai weight loading, only when decisions are queued for them; at most one execution per model per UTC day under the gross monthly cap. Human-label evaluation scored both ([#3246](https://github.com/BashfulBits/city-meeting-podcasts/issues/3246)). **Open:** promotion and publication authority are not granted. |
| Strong Towns-focused city discovery | #27/#32 (rescoped) | L1 |
| City-request issue + `/approve` onboarding | #28 | L1 |
| User "report a feed problem" template | #56 | L1 |
| Auto-detect provider from a city URL | #30 | L1 |
| Contributor scaffolding (labels, PR template, board) | #57 | L1 (partial: handoff docs shipped) |
| Pluggable inference-execution backend (compute offload) | new (Infra) | L3 · **pre-1.0 lock** — GPU/ASR interface = H13; Modal+Beam GPU adapters = H14 (built in Phase H); first LLM API adapter = R2 (dedicated infra item, ahead of its R5/R6 feature consumers) |
| Catalog scaling readiness (10→500 cities) | new (Infra) | L2 · **trigger-gated, not active-phase work** — [`review/16`](16-scaling-review-plan.md); R4 owns the search-size spike/partitioned-search launch, while S0–S4 promote one tranche at a time only when their city/metric gates are reached. GH#1014 shipped the conditional-refresh substrate; GH#1023's follow-on topology design is broken out in [`review/38`](38-discovery-centralization.md) |
| **State-store backend + Interaction seam** (coordination → R2/CAS · records → managed SQL · dynamic edge tier for alerts/API/personalization) | new (Infra) | Coordination (leases/work-queue/budget) → R2/CAS: **L3, shipped as H17**; [`review/17`](17-state-store-backend-evaluation.md). Records→SQL + Interaction seam: **L1, post-1.0** (inline sketch: §5.5) — **reprioritized 2026-07-12:** records→managed-SQL (D1/Turso, kept open) moves decisively **past 1.0** and merges with the [review/25 §3.1](25-future-features-and-architecture.md#31-the-central-recommendation-a-dynamic-edge-tier-the-interaction-seam) "Interaction seam" proposal (Cloudflare Worker + D1 + Vectorize + Queues/DO) into one initiative — design the managed-SQL store, the entity-model schema (Person/Body/AgendaItem/Vote/Document, per review/25 §3.4), and the Worker tier together when the trigger fires (federated query need, a public API, a search partition exceeding budget, or the full custom-query feed builder — review/17 §1.4), rather than scoping the DB now and the Worker tier later. Not yet promoted past L1/sketch; break out to its own `review/NN` when it becomes next-up. |
| Work distribution & sharding for distributed ASR workers | new (Infra) | L2 · Stage 1/Stage 2 substrate shipped as **H17** (closed); the remaining §6 step 4 in-Actions migration is now tracked as **H19** (its trigger fired — H14b/H14c are live); [`review/18`](18-work-distribution-sharding.md) |
| **GCP credit-backed ASR/diarization backfill campaign (Dec 2026–Jan 2027)** | [GH#3216](https://github.com/BashfulBits/city-meeting-podcasts/issues/3216) | **Superseded 2026-12-22 by the Google TPU worker (row below); one pre-cutover Batch job ran until 2026-12-28 (review/67).** The decode recipe, audit and refresh policy in §5.9–§5.14 and §7.6 stay in force. Original design: spend ~$250 of expiring GCP credits on the existing pull worker, not a new backend. Recommended: Cloud Batch **SPOT** L4 (1 GPU per region; `us-east4` + `us-central1`, quota 1 each) + GitHub diarization at 2 shards; Cloud Run L4 Delayed Jobs is the fallback. Measured backlog 11,075 claimable / ~18.7k audio-hours; spot $250 ≈ 23k audio-hours, Cloud Run $250 ≈ 9.9k (roughly the >4 h tail GitHub cannot run). An opt-in batching canary (`CITYPODS_ASR_BATCH_SIZE`, default 0; `asr-bench --batch-sizes`) is implemented and **measured non-neutral** against both the city vendor transcript and an independent CTC judge, so sequential stays the default; fractional G4 is deferred (no quota, and only `g4-standard-12` has a plausible ~1.27× L4 break-even). **Update 2026-12-12:** GPU workers now decode batched without a names list (§5.11), with batched VAD threshold 0.3 and `ASR_PIPELINE_VERSION` 5 after the first production transcripts lost speech to the default VAD (§5.12). **Update 2026-12-20 (GH#3215):** the stored-transcript audit also flags low-confidence (unintelligible) stretches from stored word probabilities, flag-only, re-scoring already-audited transcripts without a re-decode (§5.14). **Update 2026-12-21:** a weekly single-issue review (about 12 segments) collects hide/keep labels via `/apply` and proposes a threshold PR only once the labels are confident (§5.14). See [review/67](67-gcp-credit-asr-diarization-backfill.md). |
| **Google Cloud TPU transcription and diarization (`gcp-tpu`)** | [GH#3334](https://github.com/BashfulBits/city-meeting-podcasts/issues/3334) | **L2 — adopted 2026-12-22 in place of `gcp-batch`; both classes run on hourly dispatched Spot VMs.** One pull worker on Spot v5e, built in steps: `transcript-diarize` (merged; threshold tuned and pipeline version 4 with the all-city queue enabled 2026-12-30: sidecar and re-cut, diarize worker, `gcp-tpu` launcher, prefetch/overlap, failure accounting; see [review/76](76-diarization-sidecar-and-recut.md)), then `transcript-asr` (accuracy checks run on a v5e 2026-12-23 (4.52% gold WER, about 310x realtime), public-bucket upload tested; built in parallel with diarization per 2026-12-23), then same-episode pairing. Measured, compute only: $1.75 per 1,000 audio-hours for transcription with diarization against $4.33 for Spot L4 transcription alone; 4.52% gold WER against 4.42%. Transcription turns on together with recipe v6 (beam 1) and `gcp-batch` removal (GH#3334; draft PR #3335). The recipe v6 cutover and `transcript-asr` are on `main`; an unattended dispatcher runs it (review/72 §16). The credit expires 2027-01-06; what is left and how to finish within it is in review/80 §7. See [review/72](72-tpu-whisper-spot-transcription-plan.md) §14–§16. Record update files are on since 2026-12-31, and both workers claim and upload while the chip works (transcription chip busy 91-96% in the first measurements): [review/80](80-record-update-files-and-tpu-saturation.md). After the credit, diarization runs on GitHub runners with the portable ONNX engine ([review/76 §6.4](76-diarization-sidecar-and-recut.md), GH#3894; Kaggle not yet). Open: long-meeting speaker counts are unchecked (GH#3895). |

### Per-task LLM evaluation coverage (GH#1852)

Inventory taken 2026-11-28 from each eval set's own README (provenance is quoted, not inferred),
covering every purpose currently in `config/site_config.yml`'s `llm_lanes` (nine lanes). Purposes
the issue also named but which no longer dispatch (`topic-tags:prelabeler`, `r6-judge`,
`tournament:*`, `r5-benchmark:*`) are out of scope. `evals/coverage.yml` is the machine-checked
registry behind this table: `tests/test_eval_coverage.py` fails when a lane has neither an eval
directory nor a dated exemption, so a new task cannot ship unevaluated by omission. A mapped
directory is not by itself a pass; the missing dimensions are listed under the table.

| Lane | Eval set | Frozen inputs | Independent gold | Scorer | Disjoint holdout | Admission rule |
|---|---|---|---|---|---|---|
| `chapter-agenda` | `evals/chapter-agenda` | Yes (v1, 2026-09-24) | Yes — provider-published chapters | Yes (`scripts/eval_chapter_agenda.py`) | Yes (24 meetings, meeting-disjoint) | Yes (2026-09-24) |
| `chapter-locator` | `evals/chapter-locator` | Yes (dataset v3, 2026-09-26) | Yes — provider chapters; human crosswalk (39 meetings) | Yes (`manual-review-v2/score_model_arms.py`) | No — the v3 test split was spent on exploratory route selection | No — admission bar not frozen |
| `topic-tags:tagger` | None | No | No — `evals/judge/tag/gold.json` is empty | No | No | No |
| `r6-moments` | None | No | Partial — 60 decision cases, 26 human + 34 model-labeled | No generator scorer | No | No |
| `judge:anchor` | `evals/judge` | Yes (v1, 2026-09-30) | Partial — synthetic/planted truth; real-item gold empty | Yes (`scripts/eval_judge.py`, `eval_judge_contract.py`) | No | Partial — per-experiment rules, no role bar |
| `judge:sibling` | `evals/judge` | Yes (v1, 2026-09-30) | Partial — synthetic/planted truth; real-item gold empty | Yes (`scripts/eval_judge.py`, `eval_judge_contract.py`) | No | Partial — per-experiment rules, no role bar |
| `judge:adjudicator` | `evals/judge` | Yes (v1, 2026-09-30) | Partial — synthetic/planted truth; real-item gold empty | Yes (`scripts/eval_judge.py`, `eval_judge_contract.py`) | No | Partial — per-experiment rules, no role bar |
| `interactive-classify` | None | No | No | No | No | No |
| `remedy:p3` | `evals/remedy` | Yes (v2, 2026-10-02) | Partial — 27 seeds are regression truth; 10-case independent holdout | Yes (`scripts/eval_remedy.py`) | Yes, narrow — 4 recordings / 10 cases | Yes (`config/remedy.yml` five-hash gates) |

Provenance notes, from the READMEs:

- **`chapter-agenda`** — provider chapters are independent of any model; the holdout is disjoint by
  meeting but shares most cities and providers, and agendas are mostly short.
- **`chapter-locator`** — provider chapters are the target; the 16-meeting test matrix was
  human-adjudicated (`manual-review-v2`), while the wider crosswalk is an automated proxy. The test
  split is no longer blind, and "what remains before treating the matrix as an admission test" is
  still open in its README.
- **`judge:*`** — the bundling items are synthetic, the context-ladder controls are the only truth
  for real items, and there is no quality truth for quote types; `judge/tag/gold.json` and
  `judge/moment/gold.json` are empty.
- **`r6-moments`** — `evals/open-weight-decision`'s moments lane is judge-decision gold (58 of 60
  `supported`, 34 evidence passages rebuilt and labeled by Claude), so it does not establish
  moment-generation quality; `judge/moment/gold.json` is empty.
- **`remedy:p3`** — the migrated 27 seeds are explicitly "regression inputs, not an independent
  holdout or admission evidence"; the approved Denton holdout is 10 cases over 4 recordings, and
  the multi-city holdout is candidate inventory only, not frozen truth.

#### Gaps, in priority order

1. **`topic-tags:tagger`** — no frozen inputs, generator gold, scorer or admission rule; the empty
   `judge/tag` gold and the decision-only `open-weight-decision` tags lane do not cover generation,
   and this is the highest-volume generation lane.
2. **`r6-moments`** — no generator inputs, gold, scorer or rule; only decision gold exists, and it
   is 34/60 model-labeled and 58/60 one-sided.
3. **`interactive-classify`** — no frozen inputs, gold, scorer or rule for the onboarding
   classifier; `evals/remedy` exercises only the remedy caller.
4. **`judge:anchor` / `judge:sibling` / `judge:adjudicator`** — frozen inputs and scorers exist,
   but real-item gold is missing, there is no holdout, and no per-role admission bar is written.
5. **`chapter-locator`** — provider gold and a scorer exist; a fresh unseen holdout and a frozen
   admission bar are missing.
6. **`remedy:p3`** — manifest, scorer and gates exist; independent truth beyond one 10-case,
   4-recording holdout is missing.
7. **`chapter-agenda`** — no structural gap; only the documented provider/length/holdout-sharing
   limits remain.

### Deferred backlog (ongoing) — §6
**Alternate-language feeds (new, L0):** separate language feeds for the same bodies are distinct
from translation (#9). Deferred: the schema has a per-feed `podcast_language` but no per-episode
language or duplicate-meeting identity policy. San Antonio, TX is the first candidate target —
its Swagit archive publishes Spanish Council, committee, and board recordings (plus ASL copies)
that the initial English feeds exclude; see [`san-antonio-coverage-2026-12.md`](san-antonio-coverage-2026-12.md).

#9 translation · #24 bitrate ladders · #25 intro/outro stinger (GH#153) · #34 config-via-issue-comments · #40 B2 actual-cost dashboard · #42 **directory** index sharding
(review/02 Change 6; trigger-gated by `review/16` client budgets, distinct from R4 transcript-search
partitioning) · #44 structured logging · #47 map browser · #48 new-since-visit · #10 agenda-packet chapter
descriptions · #14 `podcast:person/location` tags · #33 dead-city archival · review/02 Change 5
DerivedArtifact refactor · review/04 B3 stale-record bucket leak · review/04 R4 per-host rate-limit (#39)
· admin dashboard extension (#49) · full video re-hosting · hosted DB/API (Phase-R records→SQL split out
& **promoted to Phase R** — [`review/17`](17-state-store-backend-evaluation.md)) · off-Actions media ·
coordination → dedicated KV/DO fallback (trigger-gated — [`review/17`](17-state-store-backend-evaluation.md) §8)
· 98 open code-quality/security findings from the full-repo CodeRabbit audit, triaged for fix-over-time
— [`review/19`](19-coderabbit-findings-audit.md) · per-segment source caching for multi-source concat
episodes (new, 2026-06-25 — see §5.5) · 17 findings from a manual follow-up audit (CodeRabbit CLI
unavailable in-session), triaged for fix-over-time, incl. an unguarded SSRF gap in the legacy Swagit
concat duration-probe and two more presigned-URL-into-GitHub-issue leaks beyond CR-CP-03 —
[`review/21`](21-manual-code-audit-2026-07.md) · 100 open findings from a second full-repo CodeRabbit
CLI sweep (2026-07-04), triaged for fix-over-time and cross-linked against both prior audits, incl.
two still-unmitigated **critical** GitHub Actions bugs (a `UID`-named env var shadowed by bash's own
readonly builtin, breaking `reset-backoff.yml`'s `--uid` filter; unsanitized `${{ inputs.run_id }}`
shell interpolation in `clear-materialization.yml`) and a real gap in the core SSRF blocklist (RFC
6598 shared address space not blocked) — [`review/23`](23-coderabbit-findings-audit-followup.md) ·
external-worker billing calibration + host-RSS trimming (new, 2026-07-08) — H14d showed recent Modal
and Beam ASR runs are dominated by GPU cost and are only a small CPU/RAM cost adder on the free tier, so
this stays deferred for now; follow-up scope is to (1) replace the current repo-month generic-unit ledger
with a **provider-cycle dollar ledger** keyed to each backend's real rollover date, (2) reserve work
using YAML-configured per-task/backend cost coefficients but settle the ledger against a closer-to-actual
provider signal — **Beam** via YAML-driven dollars-per-second rates times the task API runtime duration,
**Modal** via exported actual dollar cost with no rate conversion in-ledger — while persisting an
estimated runtime model per task/backend and updating it after every completion from estimate vs actual
GPU runtime, and (3) revisit the host-memory guardband once
download/decode buffering is measured well enough to safely tighten it (likely from the current 80%
toward 90%) · **H9 combined-throughput evaluation** ([GH#278](https://github.com/BashfulBits/city-meeting-podcasts/issues/278), deferred from Phase H 2026-07-10) — H14d's live telemetry, chosen default
GPUs (`Beam RTX4090`, `Modal L4`), provider-cycle dollar budgets, and the maintained local 4-shard
throughput baseline already answer the launch-gate question this item was meant to close: combined
free-tier capacity clears the 80-feed initial transcription backlog within one month with margin.
Design text kept in [review/12 §H9](12-hardening-and-efficiency.md#h9--combined-throughput-evaluation-diarization-speakerhour)
as background for a future re-open if backlog shape, provider pricing, or the diarization rollout
materially changes · **H20 external work-lease stale-claim hardening** (new, deferred from Phase H
2026-07-10) — H17/H14d fixed the material correctness/operability gaps from the first live worker runs;
remaining stale-claim ergonomics (lease age/renew-at visibility, one-owner/one-item doctoring, TTL
retune) are useful but not currently required for launch or safe routine operation; promote only if
real operator pain or repeated stale-lease incidents justify it.
**Deleted:** #5 entities/NER.

---

## §5. L1 sketches (initiatives not yet broken out)

Each: problem + 1–3 candidate approaches + rough tradeoffs. Promote to a breakout (L2) when chosen.

### §5.1 Phase R remainder

**LLM quota & cost-window scheduler (Infra — ROADMAP R13). Implemented 2026-07-17; rescoped
2026-11-21** — R13 now governs only direct synchronous callers (city onboarding, interactive remedy,
evaluation scripts) through `citypods/compute/llm_scheduler.py` and the CAS ledger
`state/llm_budget.json`. Queued work is paced by the v2 dispatch Worker (review/44, 55, 57, 58), so
R13's original "all LLM traffic" scope no longer holds; whether one accounting authority should
cover both paths is #2249 (L2 design in [`review/54` §8.15](54-provider-limit-characterization.md),
not approved for implementation). Full design in
[`review/33`](33-llm-quota-cost-scheduler.md), simplified 2026-07-16 from an initial L2 draft, then
revised again post-implementation (code review + an interface-unification pass, review/33 §13.2). Adds
the policy layer above R2's LiteLLM adapter and R10's Mistral transport as a stateless selection function
(no new persistent service): a 4-field request contract (`allowed_models`/`allow_paid`/`deadline_at`/
`purpose`), free-model protection, deadline-aware selection, and a CAS-backed quota/cost ledger shared
with review/27 §8's still-unbuilt $ budget ledger — one object, not two. Gemini's RPM/TPM/RPD quotas
and midnight-Pacific reset are enforced via that ledger with **no dedicated Gemini Worker**: unlike
Mistral's ~1–2 RPM limit, Gemini's free tier doesn't need a process that outlives a single Actions run
(review/33 §7), and a real 429 from any provider now reactively blocks that route until its
`Retry-After` hint (review/33 §7.1). DeepSeek off-peak dispatch preference ships as a config-driven price
window, not a blocking constraint. A caller that gets deferred (nothing eligible yet, a real rate limit,
or a genuine in-flight Mistral dispatch) is picked up later via a portable `JobHandle`/`reconcile()`, a
B2-backed deferred-request registry, and a once-daily sweep workflow timed to DeepSeek's off-peak window
(review/33 §10.7) — no caller needs its own retry cadence to eventually get a result. The daily sweep
reuses one decoded registry snapshot for selection, expiry pruning, and its final pending count
(GH#1020), avoiding repeated B2 reads without changing the registry schema. Provider batch
capability is deferred until a real batch-capable provider is confirmed. The city-onboarding consumer
(`citypods/discovery/classify.py`) requires a free, immediate result (`allow_paid=False`, no deadline) —
it acts on the result synchronously and already owns its own daily retry for "not eligible now"; the
scorer/evaluation consumer forces an explicit paid or free model via a singleton allowlist. The R5 topic
tagging consumer is the intentional non-interactive exception: its committed `tagging.llm_mode: dispatch`
setting uses the generic Worker transport so the Actions runner enqueues work and the deferred sweep
reconciles it later. R13 must not move provider-specific scheduling policy into either Worker.

**LLM backend + Rate-limited LLM dispatch Worker (new, Infra — ROADMAP R2 and R10).** Matured to L3 —
full design in [`review/27`](27-llm-backend-and-provider-routing.md): a LiteLLM-backed `Backend` adapter
running three providers (Gemini, DeepSeek, Mistral) under a windowed-recency allocation policy reusing
H5's ordering engine, chapter-boundary retrieval-scoped chunking, and a Cloudflare Worker (R10) that
paces requests to tightly rate-limited providers from the edge rather than idling a GitHub Actions
runner. The untrusted-output rule (all LLM output labeled, cached, never overwriting the official
record, [SECURITY.md](../SECURITY.md)) applies from the first call. **Quality assurance is two separate,
complementary designs, each broken out into its own doc 2026-07-17:**
[`review/34`](34-llm-quality-tournament-champion-routing.md) — a three-way round-robin tournament with
cost-gated per-verb champion routing (a weekly GitHub-issue ticket + checkbox approval flow), for
deciding which *provider* is best; and [`review/35`](35-llm-confidence-calibration-human-review.md) — a
per-candidate ground-truth calibration matrix (implemented, shipped as part of R5), for deciding whether
one *specific candidate* at its own reported confidence is trustworthy. Neither replaces the other.

**Agenda text extraction (new, Infra — ROADMAP R3, inserted 2026-07-14, narrowed 2026-07-16).** Matured
to L3 — full design in [`review/29`](29-agenda-text-extraction.md): extracts plain text from
`ep.links["agenda"]`/`["agenda_portal"]` (R11's discovery output) via `pypdf` (PDF) or `beautifulsoup4`
(HTML) — both new, output-affecting dependencies per `review/22`'s contract — into a content-addressed
`agenda_text_url` sidecar under `AGENDA_TEXT_PIPELINE_VERSION`, mirroring the existing
transcript-sidecar/backoff conventions exactly (`transcript_words_url`,
`transcript_timeout_attempts`/`_last_attempt`).

**Corrected and expanded, same day: backup/packet material is now in scope, stored as a genuinely
separate artifact.** The original draft excluded it citing "hundreds of pages or multi-GB" — checked, and
that number never had a real citation (the only "multi-GB" claim in this session's research describes
source *video* files, not agenda packets); the exclusion itself didn't survive scrutiny once corrected.
The real bound is non-OCR extraction (unchanged, still a non-goal): image-heavy exhibits already
contribute ~0 extracted characters regardless of the source file's byte size. Per the maintainer's
explicit requirement, backup text is a **fully separate sidecar and pipeline version**
(`agenda_backup_url` / `AGENDA_BACKUP_PIPELINE_VERSION`, its own `ARTIFACT_BLOCKS` entry), so "send just
the agenda," "send one item's backup," and "just link to it" (backup URLs are always populated even when
text extraction fails, for exactly this show-notes/HTML-rendering use case) are independent operations,
not different views over one blob. Sourced three ways with three different confidence levels: CivicClerk's
already-coded-but-unwired `agenda_packet` link (whole-meeting), `pypdf.extract_uris()` on the
already-fetched agenda PDF for internal per-item links (order-based chapter attribution, stated as a
heuristic, no new dependency), and — proposed as an R11 follow-on, not this item — Legistar's structured
per-item Attachments API. Runs as an ordinary feed-only Stage (no dedicated H6b lane) after `AudioStage`
and after R11's link-attachment point, before R5's `TagsStage`; both new `ARTIFACT_BLOCKS` entries
(`agenda_text`, `agenda_backup`) protect against regression by a scoped transcribe/align/diarize lane's
whole-record push. **Design-complete; execution should still wait on R11's real link coverage shipping** —
the maintainer's own stated bar for starting this item ("once R11 supplies agenda URLs for almost every
meeting") is a production-execution bar R11 hasn't hit yet (Part A's migration is designed but not yet
executed), distinct from this item's own design-readiness, which is now done.

**LLM-assisted city/agenda-source discovery (new, Infra — ROADMAP R12).** Matured to L3 —
full design in [`review/28`](28-llm-assisted-city-discovery.md). Pipeline: Tavily search (not LLM
recall) → one mode-aware `classify-civic-platforms` task verb against Appendix P's census → two-tier
verification (platform signature, then an end-to-end sample-episode resolution through the classified
provider's *existing* `fetch_episodes`/`resolve_media_url` — confirming a portal loads isn't confirming
media resolves) → propose, never auto-apply. **Scope was reinstated to cover new-city bootstrapping**,
previously deferred in the L2 pass as having "no existing manual process to automate against" — that
premise was wrong: this repo's own `add-city` issue template already promises exactly that, by hand;
R12 automates fulfilling it rather than inventing a new intake path. Two trigger surfaces: a daily
scheduled/new-city sweep plus weekly/manual auxiliary eligibility, and workflow dispatch for a fast
path. Evidence expires after 90 days. Maintainer approval binds to the exact bot-authored evidence and
only queues a fresh-main batch review PR; there is no direct-to-main path. The batch stages exact reviewed
paths, rechecks freshness and additivity, runs config tests, and reconciles issue state only after a
maintainer merges its PR. The companion Formspark-to-D1-to-GitHub/Discord/Resend Worker keeps requester
email private.

**Per-agenda-item cards, auto-summaries, and soundbites (#3/GH#155, #2, #15/GH#156 — ROADMAP R6).**
Matured to L3 — full design in [`review/30`](30-cards-summaries-soundbites.md). Verified before writing
that R2's `Backend` and R5's local tagging/calibration implementation are available: the discrete-label
paths (cards' tags, soundbite candidate selection) should reuse R5's generic evaluator
([`review/35`](35-llm-confidence-calibration-human-review.md)) and remain shadow-only until calibrated;
freeform summaries have no discrete label to calibrate against and depend instead on
[`review/34`](34-llm-quality-tournament-champion-routing.md)'s still-unbuilt tournament, if anything; the
non-LLM paths don't depend on either gate and can ship independently. **Cards:** extractive first
— chapter boundaries + a real transcript-text slice (not a synthesized "best" snippet) + R3's per-item
`agenda_backup` doc links joined by an explicit `chapter_index` when available, a direct payoff from R3's backup-material work this
session. **Corrected from the L1 sketch:** no vote-tally or minutes-parsing code exists anywhere in this
codebase, so "action, vote" drops out of a first cut — a card shows what was discussed, not what was
decided, until Phase F's real vote capture exists (R7's own sketch already scoped that the same way).
LLM one-liner reuses the `summarize` verb with a `scope: "item"` mode rather than a new verb, matching
the mode-aware-verb precedent R12 established. **Summaries:** inline `Episode` fields, not a sidecar —
a deliberate break from this item's other artifacts, justified by size (a few sentences, not thousands of
characters); renders as an additional labeled block on meeting pages/search, never substituted into the
feed's own `<description>`. **Soundbites:** the already-built `extract_clip`/`ClipArtifact`
(`citypods/clips.py`) has zero callers anywhere in this codebase today — this item is its first real
consumer. Two outputs from one selection decision: the `<podcast:soundbite>` RSS tag (metadata only, no
clip file needed, mirrors the existing `podcast_transcript` emission pattern exactly) and a standalone
extracted clip feeding the future Phase E highlights reel, built eagerly since the marginal cost is
near-zero once a range is picked. A longest-chapter heuristic ships free of any new dependency; a
"longest public-comment turn" variant closer to the original wording needs diarization (R7, not yet
shipped) and is deferred, not silently assumed available.

**Front-end design cycle, accessibility, and funding link (#55/#20/#54, #50, #16 — ROADMAP R8).** Matured
to L3 — full design in [`review/32`](32-frontend-design-accessibility-funding.md). First checked whether
the bare `#N` references were real GitHub issues (they're not — `gh issue view` on each resolves to
unrelated, already-closed feed-health issues; this project's older internal backlog numbering, same
system R6's cards/summaries/soundbites used before their `GH#` companions existed).

**Corrected same day: Part A specifies a design process, not a prescribed visual identity.** A first pass
drafted one specific redesign in full — a chevron treatment, particular icons, a complete color/type
system, built and shown as a live mockup. Maintainer correction, on two counts: this branch produces
roadmap/design documents, not the actual visual design; and separately, a single boilerplate-avoiding
identity handed down in prose is still the wrong shape here — a real identity benefits from seeing
genuine, distinct options side by side, not from being locked into one direction described months before
anyone builds it. Part A now specifies the process itself for whoever implements this later: ground the
direction in this project's own subject matter (timecodes, agendas/minutes, docket structure — not
generic "civic tech" or "podcast app" references), draft at least 2–3 genuinely distinct options, check
each against a concrete checklist of identifiable AI-generated-design patterns (specific combinations
like warm-cream-background + generic-serif + terracotta-accent, not "using a serif" in the abstract —
also near-black+neon-accent, purple-blue gradient heroes, Inter/Space Grotesk as "the safe font",
everything centered, `rounded-lg` everywhere), mock up the survivors against real site content, and
present them for the maintainer to choose from before any template changes. The one direction drafted
live this session is preserved as a worked example proving the process produces something distinctive —
explicitly not the chosen design. What stays fixed regardless of which direction wins: the real
current-state gaps found by reading the actual templates (the "accordion" is already a native,
keyboard-accessible `<details>`/`<summary>`; audio/video labels are today a bare `· audio`/`· video` text
suffix; subscribe buttons have zero iconography at all), Apple's official "Listen on Apple Podcasts"
badge policy (confirmed safe to use verbatim per its own published guidelines), the Overcast/Pocket
Casts/Castro licensing gap (no independently-verified official asset, so those fall back to a neutral,
non-trademarked glyph), and the icon-only-controls-never-acceptable accessibility constraint.

**Feed-page history, pagination, and RSS cap (maintainer direction, 2026-10-07; add to Part A).**
The desired podcast RSS cap is 300 episodes; website history should remain reachable beyond that
window, with a clear note that podcast apps receive only the latest 300 RSS items. Whether to keep a
fixed recent-list size or paginate through retained meetings is now an open design choice. The
current site has a 500-item "Recent meetings" list and one unpaginated archive page listing retained
episodes. Compare the user experience, page size/performance, implementation cost, and whether
pagination belongs on the main feed page, the archive, or both. This is a project choice, not an Apple
requirement: Apple's current
[RSS requirements](https://podcasters.apple.com/support/823-podcast-requirements) do not specify a
300-item maximum. The current `max_episodes` setting caps both RSS and the feed-page list, so the
redesign must split those limits without reducing historical retention or search inputs. The live
search index is currently unpublished; its restoration is a separate dependency, not something this
cap change can claim to fix. Detailed options and acceptance checks are in [review/32](32-frontend-design-accessibility-funding.md#feed-page-history-pagination-and-rss-cap-maintainer-direction-2026-10-07).

Accessibility (Part B, independent of Part A's process) gaps found by reading the
markup, not generic checklist advice: no `aria-live` region on three dynamic updates (search-result
count, play-state change, copy-RSS feedback), no skip-to-content link — plus WCAG contrast ratios
computed precisely from this project's own CSS custom properties (light-mode muted text 4.83:1, dark-mode
7.27:1, both passing AA) rather than eyeballed.

**`<podcast:funding>` (Part C) got a real platform decision, same day.** Split by audience: **GitHub
Discussions** for dev/API-style support (feed broken, integration questions — already the audience's
habit, zero new account), **Ko-fi + Discord** for sponsors/community/general feedback (Ko-fi's Discord
role-sync is native and first-party; GitHub Sponsors has no official Discord integration and would need a
self-hosted third-party bot, so it stays available as an alternative payment method rather than the one
wired to community). `<podcast:funding>` now points at a new self-hosted `/support/` page — not a
third-party link-in-bio tool — listing both surfaces, with `City.funding_url` defaulting from a new
site-wide `site_config.yml` value instead of needing per-city setup. GitHub→Discord activity updates use
a native, zero-code webhook; a scheduled `ROADMAP.md`/`CHANGELOG.md` digest bot (matching the
champion-stats-ticket/feed-health-digest pattern already used elsewhere) is flagged as a real future item,
deliberately not designed in this pass. **Part A also picked up a forward-looking constraint**: Substack
is a real candidate for a future subdomain-hosted digest/newsletter layer (confirmed: a one-time $50
mapping fee, not recurring, via the same Cloudflare DNS infrastructure this project already runs) —
whichever visual direction Part A's process eventually lands on should stay reproducible within
Substack's own customization surface, not depend on custom chrome only a fully bespoke template could
render.

**Sequenced after speaker diarization** (above, R7, matured to L3 this session) unchanged from the L1
sketch's own reasoning — the design pass needs a real answer for speaker-attribution UI before locking a
layout.

**Durable provider-failure classification feed (closed GH#379).** *Problem:* provider health beyond
`catching-up`/`stalled` currently requires log archaeology. *Approach:* persist append-friendly
episode-level failure events (provider, tenant/source, stable media identity, extensible category,
terminal/transient, first/last seen, strategy/hostname and redacted evidence pointer), then derive a
source-level current-state rollup rather than duplicating health rules. Existing Granicus circuit/proxy,
Swagit terminal-media, parser-drift, and run-history telemetry remain authoritative inputs. H16 PR3
narrowly promotes the current per-episode media-availability projection, re-evaluation contract,
redacted diagnostic evidence, and weekly review digest because feed safety needs them before Phase R.
Phase R still owns archive/page presentation, availability filters, `/admin/status` review/override
surfaces, history browsing, and the later query API. Keep the event/history schema
storage-adapter-neutral so review/17's SQL path can index it later.

**Speaker diarization + minimal attendee extraction + per-speaker pages (#7, #14, `review/25` §2.3 #11
— ROADMAP R7).** Matured to L3 — full design in
[`review/31`](31-speaker-diarization-attendee-extraction.md). Verified before designing further: the
execution-backend interface (§5.5) already includes `"diarize"` in its `Task` Literal since H13/H14b/H14c
shipped, and H6b's separate-ASR-runner blocker is cleared — this item does **not** need to build or wait
on backend dispatch, only give it a real adapter (`citypods/diarize.py`, pyannote first with a
WeSpeaker benchmark) wired into the already-reserved-but-inert `diarize`
lane/`speakers` block. Native diarization output unifies with the existing provider-diarize `speakers_*`
schema (built for PT-PR6) rather than a parallel one; meeting-wide identity reconciliation uses
cross-window embedding matching, not naive per-chunk concatenation. Attendee extraction reuses R3's own
PDF/HTML extraction functions against a newly-wired `links["minutes"]` — the identical one-line gap
`agenda_packet` had. **Calibrated provisional automatic attribution** supersedes the original
human-confirm-only gate: two golden references from distinct meetings are required, only recurring
officials are eligible, and a body/engine needs 30 reviews over 30 days at 95% precision before it may
publish. Later minutes silently reassign within the official roster or remove the name. Per-speaker pages
link named grounded quotes back to their source meeting/time, while profiles and embeddings remain private
state. H9 (deferred, not blocking) is flagged as a real candidate for reopening once this item's own cost
profile is measured — not treated as permanently settled.

### §5.2 Phase E — Engagement & Distribution

**Social syndication bot (NEW, review/25 §2.4 #13) — first post-1.0 priority.** *Problem:* near-zero-cost
reach beyond the site itself. *Approach:* an automated Bluesky/Mastodon/ActivityPub bot posts a clip +
quote + source link per soundbite highlight (#15/R6). *Adjacency:* `clips.extract_clip` already exists
and is confirmed unwired (no consumer today); soundbites (already scheduled in Phase R, R6) supply the
selection logic. This is the cheapest item in the whole post-1.0 backlog — it needs no new capture
infrastructure, only a small poster/formatter against artifacts R6 already produces — which is why it's
sequenced ahead of the rest of this table rather than waiting for the heavier digest-pipeline items below.
*Tradeoff:* moderation/defamation care on anything characterizing named individuals, same as the
"national highlights" reel below; keep it strictly quote/clip-sourced, never editorialized.

**Site-news RSS + static digest pages.** *Problem:* let people subscribe to the *project*, not just one
city. *Approach:* a generated `docs/news/` with static digest pages + a dedicated `news.xml` RSS;
content is auto-generated outlines (feature announcements + cross-city highlights). *Tradeoff:* RSS-first
= no PII/infra (fits the static model). Foundation for the newsletter.

**Weekly look-back digest.** *Problem:* "what happened in your city's meetings this week." *Approach:*
aggregate recent records (titles, #3 cards, tags, soundbites) per city/region into a static page + RSS
item; optionally per-topic. *Tradeoff:* extends #3/#4; the bridge to Feature C look-back outlines.

**"National highlights" curated reel.** *Problem:* make land-use/fiscal processes legible to a wide
audience (good public comment, good council members, transparently-quoted opposition). *Approach:*
lightly-curated, **quote/clip-driven** items drawn from soundbites + transcript spans across cities,
each linking the source meeting/timestamp; raw clips downloadable. *Tradeoff (voice):* lightly curated,
sourced — **expose the raw material** so groups take it further; never editorialize the factual record;
moderation/defamation care on anything characterizing named individuals.

**Substack newsletter channel (#18 email split).** *Problem:* reach beyond RSS. *Approach:* publish the
digests/highlights to **Substack** (external — avoids native email/PII/CAN-SPAM infra near-term); the
static digest is the source content. *Tradeoff:* some lock-in vs fast reach; keep RSS as the open mirror.

**Topic/region roll-up feeds — pre-generated combos (#12/#13/#17).** *Problem:* "all zoning items in
Texas," "everything my city council did on housing this year," "every meeting where an item was tagged
'budget' across the whole catalog." *Approach:* a **curated set** of pre-generated static feeds/pages,
each a fixed topic × region/city × (optionally) date-range combination — e.g. `zoning + TX`,
`housing + Denton, TX`, `budget + statewide, current fiscal year` — plus **OPML** export so a reader can
subscribe to a bundle at once. Pure static output, no DB, no Worker; ships the same way as the rest of
Phase E once tags (#4/R5) exist to filter by. *Why this may be worth building even before it's exposed
publicly:* the underlying mechanism — filter/aggregate records by topic + city/region + date — is the
**same internal plumbing** the weekly look-back digest and "national highlights" reel (above) need to
pull their content together. Building it as a small reusable query-and-render helper, rather than
one-off code inside each digest generator, pays for itself even if the public-facing roll-up-feed page
ships later. *Tradeoff:* combinatorial explosion if the curated combo set grows unbounded — keep the
published set curated/human-picked, not every possible cross-product.

The **fully-general** custom-query builder (arbitrary reader-chosen filters, not a curated combo) is a
separate, later item that needs the Interaction seam — sketched in §5.5 alongside the other
seam-gated/review/25 items, not here.

**Privacy-respecting download analytics (GH#125).** *Approach:* OP3-style aggregate, self-owned
analytics-prefix subdomain; no per-user tracking. Informs which feeds/cities to invest in.

### §5.3 Phase F — Pre-Meeting Foresight

**Upcoming-agenda + staff-report scraping.** *Problem:* shift from after-the-fact to ahead-of-time.
*Approach:* extend providers with an `upcoming`/agenda capability (review/02 Change 8 capability set
already exists): Legistar/CivicClerk expose structured upcoming events + published files; Granicus/Swagit
need agenda-portal scraping. Persist as forward-looking records. *Tradeoff:* provider-dependent coverage;
strongest with Legistar (#31). The data spine for alerts + look-ahead.

**Deferred document-only meeting discovery.** Some provider calendars expose meetings before or without
a recording, together with agendas, packets, or minutes. Those rows could improve Phase F's upcoming
meeting notifications and calendar awareness, but public entries for meetings with no recording are
deliberately deferred: RSS remains playable-media-only, and no document-only episode pages are created
until Phase F defines their lifecycle and presentation. This does not remove metadata pages for an
existing recorded episode when its media is unavailable.

**Upcoming-meetings `.ics` calendar (#19).** Generate per-city/body `.ics` from upcoming events; reuses
the fetch above. Static, low-cost.

**Watchlists + topic alerts (R8 extension).** *Problem:* "tell me when parking minimums hit an agenda."
*Approach:* match upcoming agenda items against topic tags (#4) → per-topic RSS first (no accounts),
email/Substack later. *Tradeoff:* RSS-first keeps it PII-free; precision depends on tag quality.

**Backup-material (packet) analysis.** *Problem:* the real decision detail is in staff reports/packets.
*Approach:* fetch the published packet (provider capability), extract text (PDF), and produce a
structured/LLM "what's being proposed" brief — cost-gated, cached, **additive + labeled**. *Tradeoff:*
PDF parsing + LLM cost; never overwrites official docs. **A minimal extraction-only slice is pulled
forward to ROADMAP R3 (2026-07-14, gating 1.0)** — the fetch-agenda-PDF + extract-text capability, with
no LLM synthesis, feeding R4's search index and R5's tag generator. The richer structured/LLM "what's
being proposed" brief described here stays fully post-1.0 in this Phase-F item; only the raw-text
extraction moves up.

**Legistar provider (#31) — InSite API.** Rich structured data: agendas, votes, rosters, upcoming
events. Unlocks #8/#14 and high-quality foresight. *Approach:* standard new-adapter work + SSRF
allowlist + fixtures. *Distinct from Phase R's calendar provider* ([`review/15`](15-legistar-catalog-provider.md)),
which scrapes `Calendar.aspx` solely to extend Granicus video coverage past the RSS view-cap; the
InSite API adapter and the calendar scraper are independent and can coexist.

**Vote/roll-call (#8) + attendee (#14) extraction.** From **platform metadata** (CivicClerk per-member
tallies) + scraped **released minutes** — **never inferred from audio**. Shared "minutes-ingestion"
component. ~$0 (parser). **A minimal attendee-only slice is pulled forward to ROADMAP R7 (2026-07-12),
gating 1.0** — just the name list of who was present at a given meeting, parsed from released minutes,
so speaker diarization (§5.1) has ground truth to match voice clusters against. That slice does **not**
need platform per-member vote tallies, roll-call linkage, or the entity model (§3.4 of review/25) — it's
the smallest possible "who was in the room" list. Vote/roll-call extraction and the richer
platform-metadata/entity-linked attendee form stay fully post-1.0 in this Phase-F item.

### §5.4 Phase C — Co-Creation & AI Audio

**Look-ahead / look-back outlines & drafts.** *Problem:* lower the bar for residents/groups to publish.
*Approach:* generate a structured outline + draft (article or podcast script) from look-ahead foresight
(Phase F) and look-back digests (Phase E), with citations to meetings/timestamps; offered as
downloadable starting material. *Tradeoff:* LLM cost; drafts are clearly "starting points," sourced.

**AI-generated discussion podcast.** *Problem:* a listenable weekly show. *Approach:* compose an LLM
host script from the outline, interleave **real meeting audio clips** (via `clips.extract_clip` + EDL)
and TTS narration, render to an episode. *Tradeoff:* the most expensive + quality-sensitive item;
gated on revenue; the untrusted-output rule applies to all generated narration. The differentiator if it
works.

### §5.5 Cross-cutting / ongoing

**Catalog scaling readiness (10→500 cities; [`review/16`](16-scaling-review-plan.md)).** *Problem:* the
existing architecture can support hundreds of cities, but provider polling, full-state restoration,
fixed shard schedules, repeated source-media downloads, and static-index rebuilds can amplify well
before city 500. *Disposition:* this is an **L2 trigger-gated program**, not a new current phase and not
a requirement to implement all ten proposed PRs now. Reuse H2/H4 telemetry, H5 durable work, H6b
source/lane sharding, H11b render isolation, H13/H14 compute offload, provider leases, and
content-addressed artifacts first.

Promotion ladder:

| Gate | Canonical action |
|---|---|
| **Current Phase R** | R4 runs the search-size spike and launches transcript search partitioned by city/source with lazy loading and byte/memory budgets. Keep per-PR artifact previews and preserve the production `github-pages` environment's verified `main`-only policy; this is release hardening, not a separate scaling tranche. |
| **Before systematic breadth onboarding (~25 cities)** | Promote **S0 measurement** only: request/byte/useful-time telemetry, current call graph, and synthetic 10/100/500-city harness. Update `ROADMAP.md`, mature that tranche in `review/16` to L3, and cut issues at promotion time. |
| **Before ~50 cities or redundant provider-call trigger** | **Promoted and implemented in GH#1014 (2026-07-25):** `SourcePipeline` now invokes adapter validators, persists conservative TTL/full-refresh metadata and normalized UID-keyed input fingerprints, and filters heavy planning to dirty episodes; append-only records and provider-error fallback remain authoritative. The remaining S1 topology work (a separately scheduled refresh producer and fully records-only Audio/ASR/render workflows) is tracked by GH#1023 and later S2 slices. |
| **Before ~100 cities or state/empty-job trigger** | **S2 state-sync slice implemented in GH#1015 (2026-07-25):** versioned root manifest, digest-targeted reads, dirty-path registration, explicit tombstones, and safe full-sync fallback. **GH#1021 (2026-07-25) now supplies the Audio demand-planner/zero-variable-worker matrix:** one canonical preflight restores state once, fingerprint-validates the source-atomic plan, emits only positive-load shards, and publishes an explicit no-op for an empty cycle. |
| **Before ~250 cities or repeated-transfer/search trigger** | Promote **S3 selective source cache + bounded adaptive controls + dirty render/search partitions**. Cache only demonstrated high-value providers/failure classes. |
| **Before 500 cities** | Promote **S4 rehearsal/readiness gate** and update the practical Actions ceiling from measurements. |
| **~1,000 cities or two sustained migration signals** | Begin the off-Actions scheduler/media-worker adapter; expected crossover remains ~1,500–2,500 cities. This stays deferred until triggered. |

Metric gates override city guideposts: any artifact lane redundantly polling provider lists; shard state
downloads >2× assigned bytes or broad hot-path listings; empty heavy jobs >5% or useful-work ratio
<80%; repeated media downloads >10% of provider bytes; city search partitions above the 1 MB target
(2 MB hard warning); or the sustained multi-signal migration gate in `review/16` §14.1. Crossing a
round-number city count without the corresponding pressure does not force promotion.

**State-store backend + Interaction seam (records → managed SQL, merged with the review/25 §3.1
"Interaction seam" proposal; post-1.0, L1).** *Problem:* everything the static architecture serves is
read-only-at-serve-time. Alerts/watchlists (Phase F), a public data API + bulk export, personalization,
the **full** custom-query feed builder (below), and semantic search at scale all need *state written at
request time* or *computation at query time* — the Jamstack model structurally cannot do this, and
there is currently no seam for it (unlike storage/compute, which have clean Protocol+registry seams).
*Approach:* one new port — an **Interaction backend** — mirroring the existing `storage`/`compute` seam
pattern, `local`/`none` default so 1.0/dev are unaffected, **Cloudflare Workers** as the first real
adapter (the granicus-media-proxy Worker already proves the deployment path; R2 is already the
coordination backend). Concretely: **D1** (the review/17 records→SQL target, backing the API/query
features), **Vectorize** (semantic search), **Queues + Durable Objects** (alert fan-out, subscriber/
watchlist state), **KV** (hot config). Design the **entity-model schema** (`Person`/`Body`/`AgendaItem`/
`Vote`/`Document`, review/25 §3.4) at the same time the SQL store is designed, even before it's
populated — retrofitting it after an API ships is far more expensive than reserving it now. **Invariant
(non-negotiable):** the public record stays static, free, and un-paywalled; the dynamic tier is strictly
additive and must never become a required path to read a meeting — Pages keeps serving the archive even
if the Worker tier is down, the same "degrade to static" discipline the storage router already uses.
*Tradeoff:* real new infra (a Worker deployment, a subscriber-data trust boundary, D1/Vectorize/Queues
billing) vs. designing it once, together, instead of a records-only SQL migration now followed by a
second redesign for the Worker tier later. *Trigger:* federated cross-catalog query need, a public
query API, a city/source search partition exceeding the client index budget, or the fully-general
custom-query builder (next) — see [review/17 §1.4](17-state-store-backend-evaluation.md). Not yet
promoted past L1/sketch; break out to its own `review/NN` when it becomes next-up. **Unblocks:** Phase
F's watchlists/topic alerts (email/push channel specifically — the RSS-only version doesn't need it),
the fully-general custom-query feed builder (next), and two ideas review/25 flags as NEW/unadopted
(a public data API, semantic search past a static nearest-neighbor index) if they're ever taken up —
none of these ship before this seam exists.

**Fully-general custom-query feed builder (#12+#13, Interaction-seam-gated — split from the
pre-generated-combos version, which is static and lives in Phase E §5.2).** *Problem:* the pre-generated
roll-up combos only cover combinations someone thought to curate and publish; a reader who wants an
arbitrary filter — "just these three tags, this one city, the last 90 days" — has no way to build one
without a request-time query surface. *Approach:* consumes the Interaction seam above directly — a
Worker-backed query handler over the D1/records store, the same handler [review/25 §3.3](25-future-features-and-architecture.md#33-search-that-outgrows-the-client)'s
graduation path names for search past the static client budget. *Disposition:* genuinely separate infra
scope from the static pre-gen version, correctly post-1.0, and one of the seam's named triggers rather
than a feature that can pull the seam forward on its own — it waits for the seam, the seam doesn't get
built just for it.

**Production/staging gate.** A live staging URL is also user-risk-triggered rather than city-triggered.
The current beta keeps `preview.yml`'s read-only downloadable PR artifact plus the sole production Pages
deploy. Before 1.0/public launch, activate a shared render-only staging site only when meaningful users,
risky URL/feed/frontend changes, multiple releasers, or demonstrated rollback pain make artifact review
insufficient. Because GitHub Actions environments do not create a second Pages site and public Pages PR
previews are unavailable, the Pages-native design is a separate staging repository/site rendering an
exact source SHA against production records read-only. Do not duplicate audio/ASR/provider polling; add
an isolated small canary bucket only for future state/artifact write-path migrations. Full design and
acceptance criteria: `review/16` §9.5.

### Granicus media reliability follow-up (#300/#39)

*Problem:* after PR #316 made endpoint issues more descriptive, endpoint issue #300 still reproduces on
GitHub-hosted runners as `RateLimitedMediaFetchError('ffmpeg source-cache hit provider throttle (HTTP
403)')` for Arlington's Granicus `media-fetch`. The representative RSS, media-resolution, chapters,
view-count, and deeplink checks pass; the failure is the ffmpeg byte fetch from
`archive-video.granicus.com`. A local serial contracts run on 2026-06-16 passed (`51943B from first 3s`),
and the failed workflow-dispatch contracts run overlapped an active sharded `audio.yml` run. So the
leading hypothesis is **aggregate GitHub-runner Granicus concurrency**, not a dead meeting URL or a
bad provider parser.

*Recommended sequence:*

1. **Reduce the actual disease first: aggregate Granicus media concurrency.** Lower
   `provider_distributed_leases.granicus.com.slots` from 6 toward 2, and consider lowering the
   process-local `provider_rate_limits.granicus.com` cap from 2 to 1. Watch Audio throughput/backlog
   against endpoint #300 closure before tuning back upward.
2. **Put endpoint contracts inside the same coordination envelope.** `contracts.yml` currently runs in
   its own concurrency group and calls the same low-level ffmpeg helper, but it does not configure or
   acquire the Audio lane's storage-backed provider leases. Either wire contracts into the shared
   Granicus lease pool for `media-fetch`, or skip/defer Granicus `media-fetch` while an Audio run is
   active. This prevents the monitor itself from becoming the extra uncoordinated fetch that trips CDN
   throttling.
3. **Only if low/no-overlap Actions-runner fetches still 403, test request-shape alternatives.** Candidate
   experiments: add Granicus-specific `Referer`/`Origin` headers to ffmpeg, let ffmpeg fetch
   `DownloadFile.php` directly rather than the pre-followed `archive-video` URL, discover a playback/HLS
   URL that Granicus serves more consistently to Actions, or move Granicus media fetching off
   GitHub-hosted runners.

*Tradeoff:* lower concurrency slows the Granicus audio backfill but attacks the likely cause. Request-shape
changes are higher risk because prior fixes misdiagnosed Granicus media 403s as signing/URL issues; keep
those experiments behind live endpoint checks and only after the low-concurrency/no-overlap case still
fails.

**Implemented (2026-06-20): step 3 via authenticated alternate egress.** Steps 1–2 did not close #300 —
the paired transport artifact returned 403 for all 12 GitHub direct cases while the same objects
succeeded from a Mac, isolating the cause to GitHub-runner egress reputation rather than concurrency or
URL shape. Step 3 is therefore taken as a closed, tenant-allowlisted Cloudflare **Worker fallback**:
production ffmpeg tries the canonical archive object directly first and, only on an immediate HTTP 403,
retries once through the authenticated Worker inside the same 1-local / 2-distributed lease and circuit
admission. Per-tenant `worker_fallback_attempts`/`successes`/`failures` counters on the circuit make
activation measurable; a misconfigured `GRANICUS_PROXY_*` pair disables the fallback safely; the bearer
header and Worker endpoint stay out of logs. The pre-merge gate (one full production-recipe encode), the
three-run post-activation acceptance criteria, the data-driven sticky-Worker/circuit-simplification
decision, and config-only rollback are specified in
[review/12 §Granicus follow-up](12-hardening-and-efficiency.md#granicus-media-reliability-follow-up-gh300--39-follow-up).

**Audio runner setup hardening (implemented alongside this follow-up).** Audio #33 showed Ubuntu mirror
fetches ranging from 4 minutes to a shard that remained in `apt-get update` for more than 4.5 hours.
`audio.yml` therefore uses a version-pinned GHCR runtime built from a digest-pinned Python base and a
checksum-pinned static ffmpeg bundle. The image is selected at step time so a failed registry pull can
fall back to the same verified static bundle on the host; a job-level container was rejected because
GitHub fails the job before steps run, making fallback impossible. The image build is scheduled weekly,
also runs on runtime-definition changes, and smoke-tests Python, ffmpeg, ffprobe, boto3, and citypods.
ASR uses the same verified static ffmpeg cache on the host, eliminating its observed 1–40 minute
`apt-get` setup variance without embedding the multi-gigabyte Whisper model. Whisper remains in the
existing Actions-cache/Hugging Face/B2 cascade, where cache hits prepare in seconds and model/runtime
versions can evolve independently. The vendored archive now bundles its third-party runtime shared-library closure (`$ORIGIN` RPATH) and license notices, so neither the Audio lane nor ASR host jobs install FFmpeg runtime apt packages; remaining OCR and build apt packages are version-pinned in `constraints/ubuntu-noble-apt.txt` and Renovate-tracked.

### Per-segment source caching for multi-source concat episodes (Shipped 2026-06-26)

*Problem:* Audio run #70 showed that multi-segment Swagit/Granicus concat episodes (`ep.sources` with
`len > 1`, owned by the `SwagitConcatPlanner` / #122) bypass `SourceCache` entirely — `SilencePlanner.plan()`
(`silence.py:288`) and `AudioStage`'s encode worker (`media.py:2265`) both explicitly skip the cache for
these episodes "by design" (the concat planner owns stable `.ref` URLs, not `resolve_media_url`),
streaming every segment directly from the provider through one `filter_complex` ffmpeg invocation with
dozens of `-i` inputs. Two related production symptoms surfaced on a 41-segment 2013-archive Granicus
concat in that run: (1) the per-input `-rw_timeout=120s` did not reliably bound a stalled segment buried
inside the multi-input filter graph — only the monolithic 45-minute `audio_encode_timeout_minutes`
Python-side backstop eventually killed it (`audio encode error ... timed out after 2699.999943974
seconds`), after ~36 minutes at 0% CPU; (2) `HOST_LIMITER`'s per-host concurrency slot (`media.py:369-374`,
issue #39) is held for the *entire* subprocess duration, so one slow concat job pins a scarce
Granicus/Swagit concurrency slot for 30+ minutes even though only one segment is transferring at any
instant — starving other shards/episodes that share the same provider cap.

*Candidate approaches:*
1. **Per-segment download via `SourceCache`** — fetch each `SourceMedia.ref` individually through the
   existing `_download_audio`/`get_or_fetch` path (already proven to enforce `-rw_timeout` reliably for
   single-source episodes) before composing the `filter_complex` graph. This releases the rate-limiter
   slot between segments and gives each segment its own ~120s timeout instead of riding the
   episode-wide 45-minute backstop — turning "one bad segment kills the whole 41-segment episode" into
   "one bad segment fails/retries in isolation."
2. **Persistent cross-run segment cache** — same mechanism as (1), but keyed so a retried concat episode
   doesn't re-stream segments that already downloaded cleanly in a prior failed attempt. Most valuable
   for archival concat episodes with dozens of segments, where today one bad segment forces a full
   re-fetch of all of them on the next run.
3. **Bound the pathological case instead of caching it** — short-probe each segment (a few seconds)
   before committing to the full concat measure pass, so segments from clearly degraded archival
   sources fail fast rather than consuming the full 45-minute backstop. Complementary to (1)/(2), not a
   substitute — it shortens the failure but doesn't avoid repeated full re-streams on retry.

*Tradeoff:* (1)/(2) lift the "concat planner owns these episodes" boundary that `silence.py:288` /
`media.py:2265` currently draw deliberately, and add per-segment disk/bookkeeping (N temp files instead
of one streamed graph) — real but contained scope. (3) is cheaper but only shortens the failure.
Related to the Granicus media reliability follow-up above and to `review/16`'s **S3 selective source
cache** scaling item (line "Promote S3 selective source cache..." in the promotion ladder) — this is a
concrete, run-evidenced instance of that broader item, narrowly scoped to the multi-segment concat case
rather than general per-provider caching.

**Shipped:** a variant of (1), going one step further than per-segment caching alone —
`SourceCache.get_or_fetch_concat` (`media.py`) downloads each segment individually (own bounded
timeout, releases the rate-limiter slot between segments, exactly as (1) proposed), then
*concatenates them once into a single local file* and renders that file as a single source instead
of still feeding N inputs into one `filter_complex` on every encode attempt. `ep.timeline`/`ep.sources`
on the persisted record are untouched (clips/soundbites still resolve through the real per-segment
EDL); only the render-time input to the encoder changes (`_concat_render_timeline`). (3) (fast-fail
short probe) and (2) (persistent cross-run segment cache) remain open follow-ups — (2) only if repeated
full concat re-fetches prove to be a real recurring cost now that (1)/Shipped has landed.

**Strong Towns-focused discovery (#27/#32, rescoped).** *Problem:* grow toward where it helps most.
*Approach:* seed discovery from cities with active **Strong Towns Local Conversations**
(<https://www.strongtowns.org/local>), prevalidate against round-one provider traps (review/02 Change 9
security gate already exists), rank by group activity + archive quality — not population. *Tradeoff:*
list maintenance; aligns the catalog with the mission. Pairs with onboarding (#28).

**City-request + `/approve` onboarding (#28) · "report a feed problem" (#56) · auto-detect provider
(#30) · contributor scaffolding (#57).** The human-in-the-loop onboarding/health loop is
sketched here; issue templates + PR template **shipped**, label taxonomy (`area:*`, `needs-*`)
**shipped**, Projects board lands at 1.0.
Handoff docs (AGENTS/CLAUDE/ARCHITECTURE/CONTRIBUTING) **shipped** with this doc set.
When the city-request/import form is revisited for Phase R, include a branding-discovery pass:
evaluate alternatives to the current `fetch_seals.py` representative-city/favicon fallback for city
colors, seals, and logos (for example official site metadata, OpenGraph icons, municipal brand pages,
Wikipedia/Commons, and operator-provided overrides), while keeping the committed entity config as the
source of truth for published branding. The review-first logo tool (`citypods/city_logos.py`,
`citypods/logo_review_issues.py`, `scripts/refresh_city_logos.py`) now covers the onboarding and
source-change logo pass with four method options (including Wikipedia/Commons seal search),
cover previews, and linked GitHub sub-issues. Pending approvals collect on one shared
`feat/city-logo-approvals` PR with review links and normal/duotone covers for every pending or
changed logo, so separate approvals do not conflict on the logo manifest.

**Pluggable inference-execution backend (compute offload).** *Problem:* heavy inference — transcription,
forced alignment, diarization, and (Phase R) text inference for summaries, topic tags, and soundbite
selection — is the project's main compute cost and the first thing to outgrow the free 4-core GitHub
Actions runner. We do **not** want to rearchitect the pipeline each time the compute home changes as the
catalog scales. The backend design must be **provider-agnostic at two levels**:

- **GPU/process backends** (ASR, diarization, TTS): `local` (current — faster-whisper/stable-ts
  in-process on the runner), `modal` (serverless GPU), `kaggle`/`colab`/`hf-spaces` (free notebook
  compute), `self-hosted` (M4/M5 Mac mini, MPS/CoreML), `aws` (Batch/EC2/SageMaker)
- **LLM API backends** (text inference — summaries, tags, soundbite selection): `anthropic` (Claude
  Haiku 4.5 / Sonnet via Batch API + prompt caching), `openai` (GPT family), `deepseek`, `gemini`
  (Google), `together` (open models — Llama, Mistral, Qwen, etc. via Together AI API); open weights
  self-hosted on a GPU backend are also a peer option

*Approach:* define one **execution-backend interface**, mirroring the pluggable storage backend in
`storage/` (same `runtime_checkable` Protocol pattern as `StorageBackend`): a small protocol
`run_inference(job) -> artifact` where a `job` specifies:

- `task` — one of the GPU/ASR verbs (`transcribe` / `align` / `diarize`) **or** the text-inference
  verbs (`summarize` / `tag` / `soundbite-select`)
- `inputs` — audio ref + optional source text for ASR tasks; transcript text + meeting metadata for LLM
  tasks
- `recipe_hash` — for ASR tasks: audio-content hash + model config (existing); **for LLM tasks: must
  include `prompt_hash` + `model_id`** so any prompt revision or model swap triggers re-derivation of the
  artifact (version-aware re-tagging), consistent with the project's content-addressed artifact strategy

The backend returns the content-addressed artifact — VTT / word-JSON for ASR; structured JSON for LLM
tasks (tag list, summary blob, soundbite timecodes). The callers (`TranscriptStage`, current `TagsStage`
/ `SummarizeStage`, a future `DiarizeStage`) stay backend-agnostic; backend selection is config/env.
The pre-1.0 GPU/process protocol remains episode-level: the public verbs stay `transcribe`, `align`,
and `diarize`. A worker may co-lease transcript and diarization work and internally combine preparation
or chunk execution without adding a public combined verb or exposing chunk boundaries in artifact
semantics. Chunk-level durable scheduling is a later measured optimization, not part of the lock.

**LLM adapter cost note.** A hosted LLM API adapter running Haiku 4.5 via the Batch API + prompt
caching costs ~2–3.5¢/meeting for tagging + summarization — well under the <$20/mo cost gate. This is
the correct allocation: LLM text tasks should use a hosted API adapter, **not** GPU credits. GPU credits
(Modal/Beam free tiers, $30/mo each) are better reserved for the genuinely GPU-bound ASR and diarization
work (H6b, H9, diarization #7). Folding `prompt_hash` + `model_id` into the recipe hash means switching
providers or refining a prompt automatically re-runs only stale artifacts without touching pipeline
logic.

**H5 manifest integration.** H5's artifact-keyed work manifest already enforces the
`audio → transcribe → diarize` DAG and explicitly reserves downstream work-class slots. The LLM
text-inference work-classes (`summary`, `tags`, `soundbite-select`) extend this DAG naturally: they gate
on `transcript: done` and consume `diarization` opportunistically (a speaker-labeled transcript improves
tag and summary quality). No manifest migration is required — H5's `buckets` reservation and
`within_days` windowing were designed with exactly this extension in mind.

**First consumers.** The LLM adapter itself now lands as its own dedicated infra item — **ROADMAP R2**
(inserted 2026-07-14, ahead of both feature consumers so neither builds it under its own time pressure).
R5 (topic tags / Strong Towns lens, [`review/14`](14-topic-tags-strong-towns-lens.md)) and R6
(auto-summaries + soundbite selection, §5.1) are the first *feature* callers of the `tag` / `summarize` /
`soundbite-select` task verbs against that adapter. H9 (free transcription-offload evaluation) is the
first exercise of the GPU backend path.

*Tradeoff:* the interface is real design work and each non-`local` / non-API backend adds a secrets/ToS
surface. But **only the `local` backend and one LLM API adapter need to exist at 1.0**; every later swap
is a single adapter. The untrusted-output rule — all LLM outputs labeled, cached, and never overwriting
the official record ([SECURITY.md](../SECURITY.md)) — applies to every LLM adapter regardless of
provider.

**The interface design — in its widened form, covering both GPU/ASR backends and provider-agnostic LLM
API backends — is the pre-1.0 lock.** The compute + inference architecture must be settled before 1.0
so post-1.0 scaling (new providers, new model tiers, new task verbs) is always adapter-only and never
touches pipeline logic. *Sequencing (revised 2026-06-12):* the GPU/ASR interface + `local` adapter ship
as **H13** (do-first — the pre-1.0 lock). The maintainer then pulled the first non-`local` GPU backends
into Phase H: **H14** builds **Modal + Beam** as free-tier-bounded async-dispatch transcription backends
(so the lock is proven by two live adapters before 1.0), dispatched from the `asr.yml` workflow; **H9**
measures the combined local-sharded + Modal + Beam throughput. The first **LLM API adapter** (evaluate
Anthropic, Deepseek, Gemini, OpenAI, Together) lands with **R2** (dedicated infra item), ahead of its
**R5/R6** feature consumers. Self-hosted
Mac-mini + AWS GPU backends stay post-1.0 (no hardware yet) — each is then a single adapter against the
same interface.

---

### Producer-lane runner reliability (2026-11-28)

**Shipped.** A 4-day Actions audit (2026-11-24..28, 960 runs) found 21 of 26 `failure` runs were
"The hosted runner lost communication with the server" in the five LLM producer lanes
(`chapter-agenda`, `chapter-locator`, `tag`, `judge`, `moments`), plus `search` and one ASR shard.
Every one died at 52-54 min (search 2h) against a 14-17 min normal pass, so they were hung, not
slow, and GitHub discarded their logs. All five lanes block on dispatch pacing, so the fix bounds
that wait rather than the lane window: `_run_policy_job_paced` leaves the handle deferred after
`_PACING_WAIT_BUDGET_SECONDS` (600s default, **cumulative per lane purpose**) **for
`PRODUCER_PURPOSES` only**, and the run exits; a live or interactive lane keeps pacing to its own
deadline because its caller needs the result in that run. That exit is the documented producer
contract ("enqueue and exit, never poll") and is what keeps `llm-deferred-sweep` at 128/128 green.
A newly registered lane must also be classified producer-or-live: `validate_lane_classification`
makes an unclassified lane a hard error instead of silently restoring unbounded pacing.

Verification is one log line per LLM-capable run: `[llm] pacing summary: <purpose> waited=<n>s
deferred=<n>`, from a run-wide registry keyed by purpose (each lane builds its own backend, so
backend-local counters would miss the lanes that paced). Green producer runs should show waits and
zero deferrals, or a deferral that ends the run in minutes rather than at 52.
Chosen trade-off: a lane that would have placed work after 10-20 min of pacing now defers it to the
hourly sweep instead of keeping a paid runner. Three smaller items ride along: a failed pause renew
is contended rather than fatal (it failed a provider-catalog reconcile), the Beam deploy retries its
apt-mirror-sensitive remote build, and `search.yml` is pinned to `ubuntu-24.04`.

**Not done (follow-ups).** `search.yml` still renders and indexes in one 180-min job; sharding the
index build (no current `search-index --shard`) would cut its runner-reclaim exposure further. A
hard stall-exit for a run that stops making progress (the heartbeat already dumps thread stacks
after 600s) is still only a design idea.

---

## §6. Deferred backlog (ongoing)

**Provider limit revalidation and burst/refill characterization — L2, #2264.**
[review/54](54-provider-limit-characterization.md) preserves the former review/48 expansion.
Periodic cap/throughput verification, exact quota scopes, production daily/monthly evidence,
provider-canonical re-check and dispatcher feedback/parity are future work. This must not block
review/48 route additions/removals or its bounded discovery-time request-cap search.
**2026-11-29:** bounded L3 design in review/54 §8.16 maps what §8.14/review/55/rate sampling already cover and
recommends keeping active burst/refill probing Deferred; optional no-spend steps (passive snapshot,
provenance sidecar) wait for maintainer priority and activation approval.

**Replace WhisperX alignment with the in-repo MMS_FA CTC aligner — low priority, #2318.**
WhisperX 3.8.x pins `torch~=2.8.0`, which blocks the torch security fixes and ASR Python 3.14
(accepted risk in [review/22](22-dependency-and-reproducibility-policy.md)). Moving known-text
alignment (`asr.py`) onto `ctc_align.py`'s MMS_FA path would free the pin, but it is output-affecting
and buys little today. Promote only if the review/22 re-review triggers fire and WhisperX hasn't moved.


Items intentionally not in a near-term phase; revisit as scale or demand warrants. (Enumerated in §4
"Deferred backlog".) Notable rationale: **directory index sharding (#42)** remains deferred because
per-meeting pages make meetings independently crawlable; promote it only if `review/16`'s directory
payload budget is crossed. This is distinct from R4 transcript-search partitioning, which is part of
the launch design in `review/13`. The **DerivedArtifact refactor** (review/02 Change 5) is now
**justified** — H12 (shipped, [PR #253](https://github.com/BashfulBits/city-meeting-podcasts/pull/253))
added the third derived-artifact type (audio M4A · transcript VTT · **word-JSON**), the YAGNI trigger it
was waiting on — so it moves from deferred to "do opportunistically now that H12's storage
plumbing lands"; **full video / off-Actions media** are explicitly out of scope now (§8); **hosted DB**
stays deferred *except* the scoped **Phase-R records→SQL** item, now promoted via
[`review/17`](17-state-store-backend-evaluation.md) (federated query / query API / state integrity).
**Archive-backfill:** promoted by the maintainer on 2026-07-26 as the bounded body-aware tiered
retention implementation in [review/39](39-body-aware-tiered-retention.md); no longer Deferred.
**Per-stage object files** (new, 2026-06-16) — split the per-source `episodes.json` into one
content-addressed object per derived artifact (`audio.json` / `transcript.json` / `speakers.json`),
each written by exactly one lane, so no shared file is ever read-modify-written across workflows. The
2026-06-16 foreign-block-preserving merge (review/12 §H6) closes the cross-lane clobber but leaves a tiny
re-read→upload TOCTOU window; this split removes the shared file entirely and pairs naturally with the
diarization lane. Sequence after the `diarize` lane lands so the file set is defined once.
**Apple Silicon inference worker — L0, post-1.0 (#2649, closed 2026-11-30).** A self-hosted Mac Mini
worker running MLX Whisper transcription concurrently with CPU `sherpa-onnx` diarization under a
two-tier supervisor, as a compute adapter on the locked `InferenceJob` interface. The design is
preserved in [review/66](66-apple-silicon-inference-worker.md); no work is scheduled.

**Ubuntu 26.04 and FFmpeg upgrade — L0, backlog (#2522, closed 2026-11-30).** FFmpeg host consumers
and the source-build job are pinned to Ubuntu 24.04 (PR #2521). A deliberate upgrade needs a
supported FFmpeg release and a per-provider output-equivalence report against the pinned 7.1.6
baseline; scope and acceptance are in [review/22](22-dependency-and-reproducibility-policy.md)
("Planned upgrade: Ubuntu 26.04 and FFmpeg"). Not scheduled.

**Model admission and reasoning-capability verification (#2247, closed 2026-11-30).** The merged
reasoning-capability preparation (#2248), varied evaluation (#2277, #2410) and the human-reviewed GLM
Flash + DeepSeek workflow (#2541) are governed by [review/51](51-unexpected-body-remedy-flow.md).
Remaining admissions (inventory of holdout cases that satisfy the admission contract, identity holds
resolved only with evidence) are proposed there, separately, when wanted; the `glm-5.3-flash` alias
was approved under #2257.

**Source-grounded financial and contract analysis (GH#1839, L0).** A future opt-in
`financial_analysis` task may use a reviewed domain model such as Ling-3.0-flash-Fin for fiscal,
budget, procurement, and contract analysis. It must be source-grounded, auditable, and explicitly
separate from general civic summarization; it does not provide legal, investment, or procurement
advice. Define task-specific evaluation and human-review thresholds before promotion.
**Video slides as timed chapter images (#26, GH#2707) — Shipped 2026-11-20,
[review/61](61-video-slide-chapter-images.md).** Designed and approved 2026-11-20 at the
maintainer's request, on by default for every city; promoted out of deferral and implemented in one
PR (#2754) without being sequenced into a phase (review/61 §13 lists where the code differs from the
design). Replaces the old agenda-PDF page approach: a dedicated `slides` lane streams the meeting video
through ffmpeg `freezedetect`, keeps one filtered JPEG per static slide on B2, and adds `toc: false`
slide entries with `img` to the Podcasting 2.0 chapters JSON. Feed-only (`feed_content_hash`); no
embedded M4A artwork, so no re-encode. A first-runs quality review (review/61 §10) can opt cities
out.
**Deleted:** #5 NER (the city's own document search is better ground truth).

---

## §7. Standing verification checklist (run on every update to this document)

Whenever this file, `VISION.md`, or `ROADMAP.md` changes, verify:

- [ ] **VISION ↔ this doc** — every long-horizon idea in VISION has a catalog entry; every Deferred
  entry is consistent with VISION.
- [ ] **ROADMAP ↔ this doc** — every committed near-term ROADMAP item has an L1+ catalog entry; statuses
  agree.
- [ ] **Catalog completeness** — every feature named in any doc (review/01–10, ROADMAP, PLAN, and open
  issues) is present, in a phase or the Deferred backlog.
- [ ] **Maturity/status consistency** — each entry's maturity (L0–L3) matches where its design lives
  (L1 inline / L2–L3 breakout) and reality (Shipped ⇒ merged PR).
- [ ] **CHANGELOG sync** — every Shipped entry has a CHANGELOG line; ARCHITECTURE.md updated if the
  architecture changed.
- [ ] **Breakout freeze** — every shipped initiative's breakout is stamped "Implemented in PR #N".
- [ ] **Cross-link integrity** — links across root docs ↔ this doc ↔ breakouts ↔ memory resolve.
- [ ] **Bump** the `Status: LIVING · last updated` date.

**2026-10-30 scoped verification — R10 row efficiency:** `ROADMAP.md`, this catalog, review/57 and
ARCHITECTURE agree that the packed-state implementation ships dormant, with the measured replay
figures and the cutover runbook in review/57. Phase R sequence and VISION scope are unchanged; no
frozen breakout is altered; local links resolve. This is a scoped check, not a repository-wide audit.

**2026-10-09 verification record — review/48 Slice 5:** the standing boxes above are reusable
checks, not permanent assertions that every subsequent edit is verified. For this change, VISION's
E/F/C directions and Deferred scope remain unchanged; ROADMAP, this catalog and review/48 agree on
L3 design accepted in merged #2208, disabled quota admission shipped in #2214, final offline
implementation prepared in #2218 under #2209, and separate live gates.
No new initiative or runtime Shipped entry is introduced. Existing Slice 4 shipped status is backed
by #2201, its CHANGELOG entry and ARCHITECTURE description; Slice 5 is not stamped implemented.
Checked all 72 unique local Markdown link targets in VISION, ROADMAP, this index and review/48;
none are missing. The status date is updated. This is a scoped change verification, not a new
repository-wide completeness audit or permission to activate probes.

**2026-10-18 verification record — pending-accounting hardening:** the maintainer explicitly
requested debugging and correcting LLM submission accounting with minimal DO row writes. This
is an operational correction within R10, not a roadmap reorder or quota increase. VISION,
ROADMAP priorities, L3 gates, and frozen breakouts are unchanged. The proposed status above makes
no live-recovery or Shipped claim. Architecture, changelog fragment, evidence, and bounded catch-up
instructions agree; local Markdown link targets added by this change resolve. This records scoped
verification rather than a new repository-wide catalog-completeness audit.

**2026-10-15 verification record — P3 daily caller PR #2447:** VISION and the Phase-H roadmap
ordering are unchanged. The P3 catalog narrative matches review/51: the Worker caller and separate
observation log shipped in merged #2447, while GitHub publication and the P2 connection remained
open at that point; exact route admissions and JEV dispatch qualification remained open. No Shipped
status was claimed for the not-yet-merged items. The
`changelog.d/p3-daily-worker.md` fragment describes the same scope, and ARCHITECTURE records the
report-only artifact boundary. Checked 280 Markdown links in this document; all local targets
resolve. This is a scoped status check, not approval to enable the daily workflow.

**2026-10-15 verification record — P3 GitHub handoff PR #2449:** this entry supersedes the earlier
#2447 record for current implementation status. PR #2447 is merged; #2449 merged at
`34b285487d3b04c9863efbbbda020d101fe4e85f`, completing bounded proposal PRs, manual issues, and
typed P2 feed dispositions through the existing issue reconciliation path. P3 implementation is
shipped; production stays shadowed until exact route/parameter admissions pass and a monitored
end-to-end cycle completes. The evaluated Sol, GLM Flash, and DeepSeek settings and remaining
admission-contract mismatch are recorded in review/51. Changelog content is kept in fragments, with
no direct CHANGELOG.md edit. PR #2449 validation included Ruff, formatting, targeted tests, and the
full local suite. This scoped verification does not authorize activation.

**2026-11-30 decision record — P3 adjudicator on Gemini Decision 1:** this supersedes the "capture
JEV Worker provenance before runtime admission" requirement above for the adjudicator role. BeatAPI
withdrew free jev-1.13 and review/58 WP3a stood its only route down (`rpd: 0`); a paused route is
never paced and never failed by the `__unroutable__` reconciler, so P3 adjudication jobs queued
under it could never run. `remedy:p3` and the two adjudicating role plans now use
`gemini/gemini-decision-1` (`gemini_decision_1_primary`, `DecisionBackend`, `decisions` shape). The
role key stays `jev`. Evidence consequences — changed plan fingerprints for `legacy-sol-v1` and
`flash-deepseek-v2` (re-qualification needed on the decision route), an unchanged
`flash-deepseek-human-v3` gate, frozen schema-1 observations that still parse, historical
eval fixtures, and queued rows that still need the deferred-registry pass — are recorded in
[review/51](51-unexpected-body-remedy-flow.md#p3-adjudicator-moved-to-gemini-decision-1-maintainer-2026-11-30).
Lane consistency now fails on any lane model whose routes are all paused, so a stood-down model
cannot stay green again.

**2026-12-17 verification record — GH#3272 moments-split amendments and review/71 shadow tasks:** `review/11`, `review/68`, `review/71`, `ARCHITECTURE.md`, and `changelog.d/3223-moments-split.md` agree that the moments split stays default-off behind `CITYPODS_MOMENTS_SPLIT`; GH#3272's `MOMENTS_PIPELINE_VERSION` "2"→"3" bump self-invalidates episodes with stored moments and states its gradual backfill story, and the new `summary`/`decision` tasks are shadow-only (no thresholds, no candidate mutation, no rendering or RSS change). The verdict for the `decision` task's `final` gate, summary gold, and any admission wiring remain open. This is a scoped verification, not a repository-wide catalog audit.

---

## §8. Codex review appraisal & post-review queue

The Codex review ([`review/10`](10-codex-architecture-throughput-roadmap-review.md)) was verified
against live code and is **accurate and well-grounded**. Disposition of its recommendations:

| Codex | Verdict | Home |
|---|---|---|
| R1 ASR benchmark → sharded split | Modify (benchmark workflow shipped; sharded split pending) | H6/H9 |
| R2 stage backlog manifest | Adopt + **extend** with a configurable prioritization policy | H5 |
| R3 projection wall-clock fix | Adopt | H2 |
| R4 roadmap/docs reconciliation | Adopt (this doc set) | H1 |
| R5 feed-health catch-up states | Adopt | H4 |
| R6 feed-validation publish gate | Adopt | H3 |
| R7 per-meeting pages + search | Adopt | Phase R / review/13 |
| R8 Strong Towns tags/watchlists/alerts | Adopt (tags now; alerts → Phase F) | review/14 / §5.3 |
| R9 contributor/agent handoff guide | Adopt | shipped (AGENTS/ARCHITECTURE/CONTRIBUTING) |
| "defer email" | Modify → RSS/static first, **Substack** shortcut | Phase E |
| module splits | Adopt opportunistically (e.g. `ops/workqueue.py` from H5) | as touched |

**Post-review code queue (historical through the shipped H1–H14a work):**
H8 resource guard (shipped [PR #235](https://github.com/BashfulBits/city-meeting-podcasts/pull/235)) →
H11a deploy resilience (shipped [PRs #239](https://github.com/BashfulBits/city-meeting-podcasts/pull/239)/[#241](https://github.com/BashfulBits/city-meeting-podcasts/pull/241)/[#242](https://github.com/BashfulBits/city-meeting-podcasts/pull/242)/[#243](https://github.com/BashfulBits/city-meeting-podcasts/pull/243)/[#244](https://github.com/BashfulBits/city-meeting-podcasts/pull/244)/[#246](https://github.com/BashfulBits/city-meeting-podcasts/pull/246)/[#247](https://github.com/BashfulBits/city-meeting-podcasts/pull/247)) →
**Do-now (this review's follow-ups):** **H12** (shipped, [PR #253](https://github.com/BashfulBits/city-meeting-podcasts/pull/253)) transcript-artifact rework (clean segment-cue VTT + a
word-JSON sidecar + version-aware gradual re-transcribe — fixes #249's word-per-cue regression and
unblocks search/clips/diarization); **H6a** ASR benchmark workflow (shipped,
[PR #256](https://github.com/BashfulBits/city-meeting-podcasts/pull/256): manual max/med/min
model + beam-size + CPU-thread benchmark before backfill); **B2** Retry-After **clamp** (fold into #39).
**Then confirm `native_audio_max_active: 4` / H1 (next):** `gh` issue reconciliation — close/narrow GH#154
(`<podcast:transcript>` shipped), GH#110 (ASR → backfill/ops), GH#141 (timeline epic; later closed);
H2 projection wall-clock fix + tests (incl. a per-run telemetry summary record — see review/12 H2);
H3 validation gate; H4 feed-health states + per-provider error rates; H5 backlog manifest +
prioritization (including an explicit alignment-deferred lane for untimed provider transcripts);
**remaining Phase H tail (canonical order, 2026-06-27):** H16 Granicus proxy validation/simplification
(GH#353) → H17 R2/CAS control plane + durable pull-work substrate (GH#390) → H18 timeline/audio
integrity repair ([review/20](20-timeline-audio-integrity-repair.md)) → H14b Modal and H14c Beam
pull workers in parallel (GH#276/#277) → H9 combined-throughput/routing evaluation (GH#278). H15
caption-trust scoring (GH#391) may proceed after H17 in parallel with the external-worker tail because
it reuses the same durable source/telemetry conventions but does not gate H14. Runtime/dependency
maintenance is the final Phase-R item, so completing Phase R—not a separate cross-phase gate—delivers
automated, reproducible, smoke-tested dependency and FFmpeg updates.
When each step completes, apply §2's Implemented-row doc updates in the same PR or immediate post-merge
docs PR.

**Explicitly out of scope (now):** move to a hosted DB/API — *with one scoped exception:* the **Phase-R
records→SQL** item (federated query / query API / state integrity) is promoted to Phase R (L1,
trigger-gated) per [`review/17`](17-state-store-backend-evaluation.md). Note **R2 object storage is not a
hosted DB** — the coordination/records → R2 move stays within bucket-as-truth and is *not* superseded by
this stance. Move media off GitHub Actions (keep as
a fallback only); full video re-hosting (deferred — storage + legal surface). **Already satisfied:** live
endpoint contracts kept out of PR CI (separate `contracts.yml`).

---

## §9. Shared conventions (referenced by all breakouts)

Pointers, not copies — the source of truth for each:

- **Identity & invalidation** — stable UID, split hashes (`audio_spec_hash` vs `feed_content_hash`),
  content-addressed keys: `records.py`, [ARCHITECTURE.md](../ARCHITECTURE.md).
- **Append-only archive** — `records.merge_persisted` (#52).
- **Stage pipeline + stop budget** — audio-affecting stages precede `AudioStage`; gate only expensive
  restartable work; deferred ≠ failed: `stages.py` docstring, [ARCHITECTURE.md](../ARCHITECTURE.md).
- **Timeline served↔source basis** — [`review/08`](08-timeline-and-content-transforms.md),
  [`review/09`](09-infra-1-9-pr-audit.md).
- **Resource/throughput model** — [`review/03`](03-resource-model.md), `projection.py`.
- **Security** — SSRF gate, ffmpeg whitelist, defusedxml, **untrusted LLM output**:
  [SECURITY.md](../SECURITY.md), [`review/04`](04-audit-bugs-security.md), `security.py`.
- **Endpoint contracts / fixtures** — [`review/05`](05-endpoint-contract-tests.md), `contracts.yml`.

### review/50 PR1 implementation clarification (GH#1968)

The maintainer confirmed in chat on 2026-09-30 that the moments `llm-capacity` token must remain
in the specified ownership table although it occurs in neither the committed fixture nor
`citypods/stages.py`; it is retained for future use in the review/50 plan. The event shape and
fixture counts match the specification (184 events: tag 24, chapter-agenda 44,
chapter-locator 39, moments 77); every fixture token is classified. Reports use the golden
table's displayed precision (mean and throughput one decimal; slope and drain two), with
full precision retained during trend and constraint calculations.


### review/50 PR2 live preflight (GH#1969, 2026-10-02)

The workflow is prepared, but live acceptance is blocked by the specified restore path.
The nine-secret read-only preflight selected 375 recent `state/run_events/` objects; none appear
in the state manifest. `pull_state(..., only_paths=...)` honors that manifest and restores zero
files, so the report has 375 skipped files and no events. A direct GET of the latest listed event
succeeds. The proposed correction is confined to `ops/backlog_trend.py`: download the exact
listed keys without the state snapshot manifest. The maintainer approved the work needed to validate the catalog backlog on 2026-10-02. The
correction reads exact listed keys with bounded concurrency in the backlog reader and adds
regression coverage; shared `statesync.py` remains outside scope. The repeated nine-secret live read passed with zero skipped files, no unknown tokens, and seven days of events for each of six verbs. Agenda backlog 727 matches Actions run 37083865479. First manual Actions acceptance remains pending workflow registration on main.


### Maintainer-directed lifecycle adaptation (2026-10-03, PR #1983)

The maintainer requested automatic discovery of new LLM verbs and tolerance of retired jobs.
This supersedes P0's fixed six-verb scheduled consumer and fail-on-unclassified requirement.
The read-only consumer discovers purposes from `llm_lanes` and additional LLM stage snapshots
from recent run events. Existing shared-stage token ownership remains explicit; generic stage
reasons are classified only by known semantics. Unknown tokens remain visible, do not fail the
scheduled report, and suppress capacity recommendations for the affected row. Strict CLI mode
remains available for diagnostics. Registry removals mark legacy rows retired; historical unknown
stages are unregistered. Neither recommends capacity. Missing telemetry is shown as unmeasured
(null backlog), never a measured zero. An empty event window is a successful unmeasured report;
unreadable input files and storage access failures remain diagnostics/errors.

Run events do not include per-purpose ownership. A new purpose sharing another verb's stage is
automatically listed but cannot have its backlog attributed until its producer emits distinct
telemetry. The reader does not guess from model names or aggregate stage counts. Producer telemetry
changes remain a separate design task; no producer, Worker, schema, quota, or recipe changes here.


### P0 backlog report accepted (2026-10-04)

PR #1983 is merged; [first manual Actions acceptance](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/37179726987) passed with zero skipped files,
no unknown tokens and seven days for all six established verbs. review/50 is frozen with the
implementation and acceptance evidence. Registry additions/retirements are automatic diagnostics;
precise new shared-stage attribution still requires distinct producer telemetry. P1–P7 maturity
and ordering are unchanged.


### Purpose-bound telemetry follow-on (GH#2001, 2026-10-04)

**Shipped / [PR #2004](https://github.com/BashfulBits/city-meeting-podcasts/pull/2004):** the maintainer explicitly requested the shared producer/job
layer follow-on to P0. [review/52](52-purpose-work-telemetry.md) owns the registration contract,
eligibility census, shared work handles, aggregate run-event snapshots and automatic report migration.
This extends frozen review/50's read-only scope without changing P1–P7 ordering or adopting review/49's
incremental ledger. New purposes need their registration and producer eligibility semantics, while
telemetry deduplication/submission accounting/report discovery are shared. Research units and partial
coverage remain explicit; no quota, recipe, pipeline-version, Worker or artifact changes are included.


Addison verified joint subscriptions (#2011, shipped in PR #2026): GUID295839 and310072
join the existing P&Z and CPAC subscriptions; GUID276855 joins P&Z only. Council canonical search
ownership, recording UIDs and audio are preserved. The full replay adds exactly three P&Z and two
CPAC memberships, with no removals or other feed changes. Other historical assignments remain
active evidence tasks.


Historical unresolved sweep: **L3**, maintainer-approved typed read-only contract in review/51,
tracked by #2013. Separate from gated P2a model policies and notification automation.


Offline unresolved-recording sweep (#2013) is prepared, unmerged. The committed case register
keeps known historical and false-inclusion cases visible; the CLI reads every cached source
once and reports unmatched raw recordings, assignment changes and missing registered records.
Feed assignments mean selector eligibility under the supplied config snapshot, not verified live
RSS exposure. Sources absent from local cache remain outside this snapshot. No legacy remedy
dispatch or scheduled notification is enabled; P2a model-policy schemas remain independently gated.


Maintainer lifted the review hold2026-10-04: code PRs receive spaced CodeRabbit reviews,
documentation-only PRs skip new requests. This paragraph records historical review policy; it is
not a hold. Follow-on L3 slices in review/51 remain individually scoped, and human merges only.


Council ownership correction (#2015) shipped in PR #2019:25 proved exact aliases replace broad
substrings;549->501 selector replay removes47 P&Z-only work sessions and one ceremony, preserving
all genuine Council/joint memberships, records, UIDs and hosted audio. P&Z search attribution is
corrected where Council previously matched incorrectly. No audio invalidation, pipeline changes
or backfill.


Bond family correction (#2016) shipped in PR #2020: four verified committee recordings gain
Addison: Bond Committees subscriptions with original UIDs/audio. Existing other memberships
are unchanged; canonical search attribution corrects the erroneous unmatched BZA fallback to
Bond. Council recommendations remain Council-only. No audio backfill or stage invalidation.


TIRZ ownership correction (#2017) shipped in PR #2021: official dated board agenda moves only
GUID394474/UID757ab2a4aaf9bbca from Council to Addison: TIF Meetings. Canonical search attribution
changes accordingly; original raw record, UID and hosted audio remain. After the Council narrowing,
500 original Council selections remain. No audio invalidation or backfill.

### Dispatch write-accounting correction (2026-10-04)

A live DO log showed `rows_written_today` falling from 4,620 to 4,590 when the constructor
ran again. The former in-memory tally waited for a later claim/enqueue flush; repeated
hibernations discarded it. Cloudflare measured 65,457 writes from 00:00–17:00 UTC, while the
scheduler reported approximately 4,600. The 05:00–17:00 dashboard window measured 48,945
writes, consistent with the API; this was a time-window difference, not conflicting billing.

The corrective [PR #2008](https://github.com/BashfulBits/city-meeting-podcasts/pull/2008)
persists accounting atomically with each writing transaction, includes its
own row, restores memory on rollback, and provides an authenticated same-day monotone floor
repair with an observation cutoff and audit reason. The real-runtime benchmark verifies
recreation and measures 21.58 billed rows per completed first-try job at four jobs per bundle.
Projection constants include the added writes (8 per bundle, 28 per lease, 5 per cleanup job);
configured quotas and safe stops remain unchanged. No artifact backfill or pipeline version
change is required. Historical lost counts require an explicit platform-derived estimate;
a sparse live-tail sample is insufficient to recover all daily events.

**Maintainer-authorized live repair (2026-10-04, PR #2008 remains open):** deployed commit
`98b60591` as Worker version `eb7bd989-b393-418e-9cbc-df563ab0d112`. A five-minute,
automatically expiring global pause held new claims during deployment and repair; it was
explicitly resumed immediately afterward. Cloudflare's account aggregate for the only live
DO, from 00:00–17:30 UTC, measured **66,861 billed rows**. The operator raised the floor to
**67,861** (measured total plus an explicit **1,000-row reporting-gap reserve**); the repair's
own two writes produced 67,863, and resume's two writes produced **67,865**. The prior live
counter was 4,681. Both admission gates remained open at the unchanged 90,000-row safe stop.
This is a conservative repaired estimate, not a claim that sparse logs recover every event.


### Addison implementation and remaining gates (2026-10-04)

Public Input/BZA display (#2010), verified joint subscriptions (#2012), read-only unresolved
sweep (#2014), Council exact ownership (#2019), Bond family (#2020), and TIRZ ownership (#2021)
are **Shipped** through human merge commits. Build & Deploy succeeded on main `1a90c62e`.
Their bounded contracts in review/51 are frozen; remaining historical cases remain active.

CodeRabbit reviewed #2010 before its prose corrections. #2012/#2014/#2019/#2020/#2021 were
human-merged before their queued substantive reviews; skipped bot checks are not reviews.
This review gap remains explicit, rather than being represented as completed bot coverage.
Joint participant discovery in website search/browse is tracked by #2018 for the R8 redesign,
with canonical page ownership separate from proven participating-body membership.
The 2016 joint subscription, historical excerpts/media, missing official meeting recordings,
PID winner approval, and P2a proof/binding schemas retain their specific evidence/approval gates.


Archive-only visibility: **L3**, maintainer approved all six Addison dispositions and the exact
serialized implementation contract in review/51. Retention and direct archive access remain separate from public discovery.


Archive-only #2023 is prepared in a separate code PR: six exact Addison dispositions filter
public discovery across the shared source while direct raw archives/audio remain. Source-scoped
policy hashes rebuild feed/search/browse projections on changes and reversal. Read-only deployed
RSS verification closed 56 assignment cases; eight historical cases remain visible. Human merge
and current-head CodeRabbit/CI validation remain required; no audio backfill or stage bump.


September2016 Council/P&Z joint correction: L3 bounded review/51 contract; restore only the
missing Council subscription, retain P&Z and stable recording identity, use existing canonical
Council page choice with participant discovery deferred to #2018. Human merge/deployment gated.


September 2016 joint correction (#2025) shipped in PR #2026: exact GUID55634 adds Council
while retaining P&Z and UID383dfdfed6140400/audio. Full 822-record ownership replay adds exactly
one Council membership (500 to 501), with no other feed changes. Existing canonical page attribution
is Council; participant discovery remains the #2018 redesign follow-up. Its deployment case is
resolved; #2026 merged before substantive review, an explicit review gap.

Arlington Community and Neighborhood Development ownership: L3 bounded review/51 contract.
Four official standalone committee recordings move out of Council into a dedicated exact-label
feed; preserve the intentional All Meetings aggregate. Environmental Task Force assessed separately.


Arlington CND #2038 shipped in PR #2040: four verified committee recordings receive a dedicated
exact-label feed and leave Council, retaining the All Meetings aggregate and original UID/audio.
No stage invalidation or backfill. Five deployed ownership cases were later verified in PR #2059;
the All Meetings historical RSS truncation is not a completeness claim.
### Archive-only and 2016 joint shipped (2026-10-05)

Implemented in human-merged PR #2024 (archive visibility) and PR #2026 (joint subscription).
Their bounded implementation contracts are frozen. Main `355bad56` Build & Deploy run
37480863678 succeeded. CodeRabbit substantively reviewed #2024 head `56e2cb8e` with no remaining
actionable issues; #2026 was merged before its substantive review slot, an explicit review gap.
No stage/audio invalidation or backfill. Both joint feeds carry the same original UID/audio; its case
is resolved.

The deployment report verifies all six approved Addison Archive-only UID/GUID pairs absent from all
ten current Addison RSS feeds and both Town Meetings browse pages, with all six direct raw pages
returning 200. Citizen Advisory UID`63b22f80ce9500ff` remains in the Town Meetings RSS and browse
pages; the maintainer accepted this Public Input classification for P0 on 2026-10-07. Its exact
program-to-recording link remains unknown, and the archive listing count is not evidence of a
missing part. Search routes `/search/` and `/data/search/manifest.json` returned 404; live search omission
was not independently observed. The six publication dispositions are resolved, while their
historical content/institution uncertainties remain recorded. The Citizen Advisory classification
case is also closed by the maintainer's 2026-10-07 decision; the historical binding uncertainty
remains documented. The register now has 160 resolved and nine open cases; see
[the exact checks and response hashes](evidence/addison-archive-live-2026-10-06.json).

Luncheon direct archive route: L3 bounded review/51 contract, maintainer authorized access fixes
2026-10-05. Exact raw selector admission only, preserving archive-only public exclusion.

Dallas Redistricting Council leakage: L3 bounded review/51 contract, official dated Commission
agenda verifies one wrong Council override; preserve existing Commission subscription/UID/audio.


Dallas Commission correction #2034 prepared: remove only GUID203320 Council inclusion;
retain dedicated Commission feed and original UID/audio. Human merge/deployment verification gated.

Denton Health & Building Standards: L3 bounded review/51 contract for four exact verified
commission records, dedicated feed and Council correction; preserve Council/Library joint.

Denton Health & Building Standards implementation #2044 was human-merged on 2026-10-05
at10:00:30Z, before substantive CodeRabbit review and before PR CI completed. Record this review
gap explicitly; skipped automatic review is not coverage. Full4918 offline tests passed locally.
Deployed membership verification remains pending; four cases stay open.
Denton #2042 prepared: four verified Health & Building Standards Commission records move
out of Council into their dedicated exact-GUID feed. UID/audio/raw records and Council/Library
joint are retained. Cases remain open until deployed verification; no stage invalidation/backfill.

Denton Library Board: L3 bounded review/51 contract for two standalone transfers and one
Council/Library joint membership addition, preserving the Council subscription.

Denton Library #2045 prepared: two standalone recordings leave Council for Library; the
Council/Library joint joins Library while retaining Council. Original UID/audio/raw records
retained, no stage invalidation/backfill. Deployment verification required before case closure.

Denton TIRZ board ownership: L3 review/51 exact-eight-record contract, separate Zone1/Zone2
feeds, Council departures with original UID/audio retained.

Denton TIRZ #2048 prepared: eight standalone board recordings leave Council, six for Zone1
and two for Zone2 dedicated feeds; preserve raw UID/audio. No stage invalidation/backfill.
Cases remain open until deployed verification.

Denton Special Citizens Bond Advisory Committee bounded ownership is L3 in review/51
(#2051): exact June 6, 2019 GUID/body only; preserve identity and all other feeds. Deployment
verification remains a separate gate; no standing or dissolution inference is authorized.

Denton Bond committee #2051 is prepared under the committed review/51 contract: exact GUID
28865 moves from Council to its dedicated feed; raw UID/audio remain unchanged. Deployment
verification is pending; no lifecycle or broader committee-family claim is made.

Denton bounded ownership corrections are Shipped in #2043/#2044 (Health Commission),
#2046/#2047 (Library), #2049/#2050 (TIRZ boards) and #2052/#2053 (2019 Bond committee).
Review/51 contracts are frozen/stamped. Deployment verification and the explicitly recorded
Health/TIRZ/Bond review gaps remain audit obligations; this is not full catalog completion.

Arlington Environmental Task Force exact six-record correction is L3 in review/51 (#2055).
Preserve All Meetings and raw identity; no standing-status or dissolution claim. Deployment
proof remains separate from the complete-source selector replay.

Arlington ETF #2055 implementation is prepared under the exact six-record review/51
contract: dedicated feed, only Council ETF term removed, All Meetings/raw UID/audio
preserved. Deployed verification pending; no standing or dissolution inference.

### Dispatch quota-schema incident correction (2026-10-05; shipped in PR #2057)

Maintainer-authorized fix for PR #2028's missing startup-readiness entries: quota definitions now
supply readiness, additive migration, and mutation preflight from the same four-column list.
Otherwise-current objects add only missing columns, verify before RPC activation, and do no schema
or data writes on later startups. A zero-row mutation preflight prevents stale quota schemas from
repeating expired-lease/job/index writes before failure; the instance blocks RPCs until recreation.
Partial migrations resume at missing columns; transient preflight read errors remain retryable.
No throughput/quota changes, model/recipe change, pipeline-version bump, or artifact backfill.

Rollout evidence: code `5b3b9f6` deployed through the existing Worker workflow as version
`266f6645-51c9-41f8-85f3-c7c4e4f4cee9`; detailed stats now succeed. Maintainer-reported 90,000
account rows supplied a conservative same-day floor (31,780 -> 90,002 including repair writes),
not an exact billing reconstruction. Live migration added five writes, reaching 90,007; ingress
and claims remain closed until UTC reset. All 374 Worker tests passed locally and in deployment;
all 4,925 Python offline tests were verified (the isolated-import test required a separate editable
installation because the primary checkout was unreadable). Real workerd guards and accounting,
compiled-config checks, packaging, Ruff/formatting, and PR CodeQL passed. CodeRabbit automatic
review was disabled; skipped review is not substantive review coverage.

Arlington exact ETF correction Shipped in #2058; review/51 bounded contract frozen/stamped.
Six deployed ownership checks remain pending. The aborted pre-merge review request is an
explicit coverage gap, not substantive review completion.

Dallas exact November2023 CBTF ownership correction is L3 in review/51, issue #2062.
One verified recording only; broader CBTF/subcommittee census remains evidence work.

Dallas #2062 exact CBTF correction prepared: full5,353 replay Council358→357/newtaskforce1,
4,929 offline tests passed14 deselected, wholeRuff463/format pass. Deployment closure pending.

Dallas #2065 four additional verified CBTF recordings are L3 in review/51. Exact inclusion
only; remaining task-force/subcommittee/town-hall proof remains active.

Dallas #2065 four-record coverage prepared: full5,353 replay changes only CBTF1→5;
4,933 offline pass14 deselected, wholeRuff463/format pass. CI/review/deployment pending.

### Ownership selector rule audit — L2, October 5 follow-up

Maintainer requests reusable institution rules instead of repeated per-record inclusions where
labels reliably distinguish bodies. Start with Dallas standing Economic Development versus
its separately convened 2024 bond subcommittee; use existing complete-label selectors and
full-source positive/negative replay. Preserve genuine joints and ambiguous-record proof gates.
The bounded design is in review/51, “Dallas reusable Economic Development ownership rules”.
Existing prepared PR #2066 remains unchanged in production config/tests; this audit is follow-up.

Dallas reusable Economic Development ownership rules are now **L3**, issue #2068, with the
11 standing aliases, separate stable bond label, named tests and full-source replay in review/51.
Status: Prepared; deployment proof remains required for case closure.

Dallas reusable Streets bond ownership rules: **L3**, issue #2081. Complete standing aliases,
four stable bond labels, preserved GUID exceptions, eleven original fixtures and full-source
positive/negative replay are specified in review/51. Recording/deployment proof gates remain.

Dallas2017 bond proceeding ownership: **L3**, issue #2083. Exact provider agenda hashes bind
one formal taskforce meeting and two public town halls despite their shared misleading label.
Separate exact subscriptions and unchanged original records/audio per review/51; deployment pending.

Separate bounded static search job: **Shipped** in #2087, #2084, maintainer-approved20minute ceiling and
same-run snapshot/staged publication contract in review/51. No public schema or record writes.

Fort Worth EMSISD participant #2086: **Shipped** in #2088; original audio verified deployed,
bounded contract frozen and substantive review gap recorded in review/51.

Dallas #2092 additional three CBTF proceedings: **Shipped** in #2093; verified archive/source
bindings, two exact ambiguous-label pins plus one reusable chairs-meeting institution alias.
Existing holders/raw UID/audio preserved; full replay and deployed proof gate closure.

Dallas #2094 dedicated bond Critical Facilities institution: **Shipped** in #2095. Exact full
label, independent institution plus dated archive/source chapter proof; all prior holders
preserved. Missing August15 minutes documented; deployed verification gates closure.

Dallas #2094 shipped: exact Critical Facilities feed; case open until deployment proof.

Dallas reusable Streets #2081: **Shipped** in #2082; exact2017 #2083: **Shipped** in #2085.
Review/51 bounded contracts frozen; substantive review gaps recorded. Deployment closures pending.

Dallas bond Flood institution: **Shipped** in #2091, #2089, reusable complete label and independently
convened official minutes/source chapter binding. Implementation prepared with original fixture;
5353-record replay adds only one Flood subscription. Original UID/audio verified in live Flood RSS on 2026-10-06.

#2087 checkpoint extension shipped: working shards/cache resume across
runs, while deferrals overlay only last-complete search output on freshly rendered pages.
Cross-run completion/deferral/resumption and malformed-checkpoint tests cover the review finding.
Human merged at 10:04:48 UTC; checkpoint fix lacks substantive review of its new code.
Review gap retained; live search and archive visibility verification remain outstanding.

Dallas May25 CBTF exact retained binding #2097: **L3, implementation prepared**, review/51; only GUID233037.

### #2098 Fort Worth Gas Drilling Task Force participant — L3

Two exact official opening slates bind125/127 to Council/Task Force joint proceedings.
Implement the dedicated participant subscription under the bounded contract in
[review/51](51-unexpected-body-remedy-flow.md#fort-worth-gas-drilling-task-force-joint-participant--l3-2098).
Preserve both UIDs/audio/Council eligibility; keep cases open until deployment.6334 remains
a source-version discrepancy, not an approved split or winner.

## Deployed ownership checkpoint — 2026-10-06

Implemented in PR #2099 through #2096 and PR #2100. These bounded contracts are
frozen; #2100 merged before substantive review. Seven deployed RSS/audio checks
close only their assignment cases. See [deployment proof](deployed-ownership-proof-2026-10-06.md).

### P0 Dallas Streets dual-feed correction — L3 (#2170)

Restore four explicitly approved historical recordings to Transportation and Infrastructure
while retaining their dedicated bond feed. Bounded contract: review/51's four-record section.
Independent agenda/source questions stay open; verify deployment after human merge.

### P0 search completion — historical investigation (2026-10-08)

Confirmed within-source progress loss can prevent a bounded search build from ever finishing.
The investigation led to the per-record checkpoint fix in #2174; keep20minute ceiling. See review/51 and its dated search investigation evidence.
The four-record Dallas Streets correction #2171 is Shipped; live deployment verification remains
pending and its independent evidence cases stay open.

### Search per-record resume — Shipped (#2174, issue #2173)

Implemented in #2174; preserve20minute budget and four-hour cadence. Production verification
is pending behind the existing deployment queue.

Search budget extension: **L3**, maintainer-approved 120-minute work window and 150-minute
search job timeout, retaining four-hour cadence. Progress is emitted in logs and summary.
Bounded contract: review/51, Search two-hour budget and progress visibility (2026-10-08).

### Search completed-source record reuse — L3 (2026-10-08)

Approved follow-on: retain private per-meeting search documents after source completion so
changed sources rebuild only changed meetings. Contract: review/51, Retain meeting documents
after search source completion. Budgets, cadence and complete-index publication remain unchanged.

### Search HTTPS browser asset loading — L3 (2026-10-09)

Published search currently fails in HTTPS browsers because asset requests use HTTP. Correct
search-page asset URLs and support existing same-host HTTP shard URLs without rebuilding the
index. Bounded implementation contract: review/51, Search browser mixed-content correction.

### review/51 P2a policy foundation — Shipped, PR #2213 (2026-10-09)

The maintainer approved the typed official-evidence packet and exact city/source template binding.
Implement only the policy parser, immutable indexes, deterministic owner lookup and existing guard
integration specified in review/51. No feed activation, ledger, evidence-v2, model admission or
production publication changes. P2b/P2c and P3–P5 remain gated.

P2a implementation prepared: strict policy/proof validation and shared source-local resolver;
production template list remains empty. Persistent excluded/watch dispositions, P2b/P2c and
model admission remain separate gated work.

P2a implementation issue: [#2211](https://github.com/BashfulBits/city-meeting-podcasts/issues/2211).

P2a merged in [#2213](https://github.com/BashfulBits/city-meeting-podcasts/pull/2213); no templates
activated. The final minor parser fix has an explicitly recorded fresh-review gap. P2b complete
coverage report is approved L3, report-only; the maintainer approved its schema and staged
activation in chat on 2026-10-09.

P2b implementation issue: [#2216](https://github.com/BashfulBits/city-meeting-podcasts/issues/2216).

P2b issue #2216 is **Shipped in PR #2215**, as an opt-in complete body-coverage report. Retained and current
source observations are replayed without editing assignments; configured matches and policy
proof remain separate. No daily-alert activation or persistent disposition ledger is included.

P2b code #2217 merged through parent #2215 to main at 01:10:34 UTC on 2026-10-10.
The final disclosure fix review gap is recorded in review/51. Daily alerts, persistent
dispositions and feed assignments remain unchanged. All six carried historical cases now have
approved terminal dispositions; the register is 169 resolved, zero open.

### review/51 P2c1 decision memory — Shipped (#2231)

P2a/P2b and historical closeout are shipped. Next proposed slice is a strict immutable decision
event and pure causal fold, specified in review/51. Explicit assigned/excluded/watch/not-pursued/
rejected dispositions stay separate from workflow state. No storage writes, alert suppression,
model calls or feed changes. Implemented in #2231; exact schema and unchanged-watch semantics
are approved. Follow with source-event persistence and report-only audit integration as separate slices.


### review/51 P2c2a decision event persistence — Shipped (#2237)

Source-local memory validation shipped in #2231. Next proposed contract in review/51 adds
immutable B2 event append under the existing remedy lease and strict source-scoped reconstruction.
No storage adapter/routing changes, coordinator, workflow activation or scan suppression. The
maintainer approved the exact append/strict-load interface in chat on 2026-10-09. Implementation
is prepared under #2236; later trusted entrypoints and audit integration preserve pending-watch
grouping and quiet unchanged scans.


P2c2a merged at 2026-10-10T04:23:55Z. Final CI passed; substantive CodeRabbit coverage was absent
before human merge and is explicitly recorded in review/51. No production caller is enabled.

P2c2b trusted decision actions and retry recovery shipped in
[PR #2244](https://github.com/BashfulBits/city-meeting-podcasts/pull/2244); P2c3a
remembered-decision comparison shipped in
[PR #2245](https://github.com/BashfulBits/city-meeting-podcasts/pull/2245).
They provide callable validation/recovery and a local report CLI. Scheduled callers, automatic
coverage projection, recurring alerts, and publication coordination remain gated; these are the
remaining P2 integrations before P3's decision ledger is connected to the production workflow.

P1 completion prerequisite (2026-10-10): maintainer approved scoped existing-route reasoning
capability metadata and local credential-wrapper evaluation. Exact prerequisite contract is in
review/51; holdout truth and final production admissions remain evidence-gated. Complete P1
before the authorized P2 production connection. No new evaluation workflow is required.

### review/51 P1 capability prerequisite — Shipped (#2248)

Merged 2026-10-10 at 855cc593. Native Gemini high-thinking capability metadata, compiler
high/max support and the independently approved Denton holdout are shipped. Production
admissions remain empty; P1 live model qualification is still pending. Both CLI and GitHub
reviews completed; valid documentation findings were fixed and all final-head CI passed.
Primary and secondary candidate routes each have a 20-request daily cap; local evaluations
use shared quota accounting and bounded batches.

P1 evaluation continuation #2251 — L3 approved: local immutable per-job checkpoints, explicit
resume and physical-route daily-cap preflight, with evaluation-only timeout controls. Exact
file/function/test contract is in review/51. No production activation.

### review/51 independent reviewer capability — L3 (#2253)

Approved 2026-10-10: evaluate existing free NVIDIA Kimi K3 at documented maximum reasoning,
with shared quota accounting and frozen results. Bounded file/test plan in review/51; no
production route selection, quota or admission change.

P1 comparison diagnostics: approved bounded Gemini/DeepSeek diagnosis, GLM baseline and
durable evaluation artifacts; see review/51. Production activation remains unchanged.

Review/51 P1 patient comparison follow-up (2026-10-10): maintainer approved
full NVIDIA GLM 5.3 and free BeatAPI Astra/Sol/DeepSeek V4.1 Flash quality and
latency baselines, plus temporary Gemini primary/secondary pauses and a scheduled
quality recheck. L3 and scope are in review/51; evaluation-only scaffolding/results
live in evals/remedy/results/p1-patient-2026-10-10/. No admission or production
route activation follows from default-reasoning comparison results.

PR #2256 merged 2026-10-12 with the approved GLM/DeepSeek comparison diagnostics and retained
results. The separately approved 60-recording backlog challenge is frozen under
`evals/remedy/holdout/backlog-varied-2026-10-11/approved-v2/`. Its first candidate-specific
pilot batches score Flash-Lite 5/6, Kimi K3 7/8, full NVIDIA GLM 5.3 8/8 and OrcaRouter GLM 5.3
Flash 8/8 on supported-claim checks. The same Dallas multi-feed membership was missed by Flash-Lite
and Kimi. All eight GLM Flash responses remain held because the response model name differs from
the requested catalog ID; see #2257. This regression challenge has no blind-owner truth and yields
zero admission-eligible cases. Further balanced pilots and the approved full comparison remain
pending shared provider capacity; production admissions remain empty.

<!-- review/48 activation checkpoint -->
Input calibration canary #2221 has a concrete proposed one-route, one-week plan in
[review/48](48-provider-catalog-reconciliation.md#proposed-input-canary-activation-contract--2221-2026-10-10).
The maintainer approved six weekly input calls on one verified Groq route; output and broader
rotation remain gated on separately reviewed evidence.

Review/48 manual calibration trigger: L3 approved contract under #2221 for selectable approved routes/
dimensions and separately bounded manual allowance; exact numerical and session/schema contract approved 2026-10-10.
See [review/48](48-provider-catalog-reconciliation.md#manual-calibration-trigger-contract--2221-follow-up-2026-10-10-l3).

Manual-trigger implementation is prepared under #2221 following the approved L3 contract;
explicit manual execution, input evidence acceptance, output authority and broader rotation remain gated.
The 2026-10-11 provider-neutral probe-search update separates rate-limit recovery from input,
output and combined-context boundaries. Adapters with typed evidence can wait/downshift or refine
their own comparable bracket; unknown provider errors do not become numeric bounds. Groq is the
first typed TPM adapter. The reducer cannot change configured TPM or Worker authority; the contract
is recorded in review/48 §8.12.
The focused Groq manual probe follow-up keeps scheduled/manual authority separate: manual input may
reach 16,384, scheduled input remains 8,192 and ordinary jobs remain at 7,125. The 2026-10-11
manual attempt allowed up to six calls but stopped after one 10,467-token input reservation. It
returned no parsed provider counts or completion reason, so it supplies no size evidence. A
manual-only sanitized error-body diagnostics follow-up precedes a repeat at the same target. The
manual artifact may include up to 4 KiB of HTTP error response text after redacting the active
credential and generated probe prompt; scheduled artifacts remain body-free. This does not widen
route/dimension authority or enable runtime updates.
Since 2026-10-17 the dispatch Worker also *learns* each route's accepted and refused input sizes
from production traffic ([review/55](55-adaptive-input-token-admission.md)); any probe-based
maintenance designed under #2264 should treat those learned values as the primary evidence.

The former automatic runtime request-ceiling design is now Deferred under
[review/54](54-provider-limit-characterization.md) and [#2264](https://github.com/BashfulBits/city-meeting-podcasts/issues/2264).
Its historical L3 designation no longer authorizes implementation or activation; fresh design
and prioritization are required. Discovery-time request-cap search remains in review/48 §8.13.

### Review/48 scope correction and new-route cap discovery — L3 (2026-10-11)

Implementation tracking: [#2271](https://github.com/BashfulBits/city-meeting-podcasts/issues/2271).

The maintainer retains route discovery/addition/removal and bounded new-route input/output/total
request-size search in review/48. Seek verified admitted/refused brackets at strict 0.5% width;
stuck sessions checkpoint partial evidence and a maintainer `test again` resumes on a later day
using authenticated compatible history. No configured new-route RPD is required; provider quotas
and finite execution escape bounds still apply. Existing runtime adaptations remain intact.
For the reviewed route addition, authenticated input admissions map to `hard_input_ceiling`; the
operational context window covers the provider claim or measured input plus actual generated output,
with the original claim/source retained for review. Two compatible admissions from distinct
successful runs are required before `/apply` offers that cap (superseded by the 2026-10-14
decision below: one successful authenticated discovery run supplies the cap evidence).
Implementation is tracked by #2271.
Explicit quota-pool/schema enforcement needs a separate bounded design; periodic empirical
quota/cap revalidation, overflow/refill and broader pacing redesign are Deferred under
[review/54](54-provider-limit-characterization.md), tracked by #2264. Previous review/48 §8.12 L3
automatic runtime ceiling direction is superseded by this scope decision.

Review/48 §8.13 specifies the offline discovery/report/retry contract: 64 submissions, 20 minutes
and finite token reservations per candidate; separate authenticated 90-day histories and next-day
`/apply` retry receipts. The first live activation is restricted to one exact free candidate in a
manual run; the provider-wide v2 pause is required. The maintainer accepted unknown/shared quota
scope for this bounded first canary because the candidate is not yet dispatchable by this repo.
One-candidate activation shipped in [#2281](https://github.com/BashfulBits/city-meeting-podcasts/pull/2281).
A high-first search follow-up starts new input searches at 500,000, halves typed refusals down to
a 2,000-token floor, grows successful probes toward the 1,000,000-token input ceiling, and uses
midpoint refinement once it has both admitted and refused bounds. Its bounded allowance is
8,388,608 input tokens per candidate and 16,777,216 per maintenance run. Pure input probes now
request up to 16,384 output tokens (64 times the earlier 256-token cap) so reasoning-heavy replies
can complete the fixture; typed output-cap refusals reduce that counterpart and use a new control
identity. Aggregate output budgets remain unchanged, so an interrupted search preserves its bracket
for authenticated `test again`.
The first selected candidate, OpenRouter `nvidia/nemotron-3.5-lightning:free`, returned
HTTP 200 for all four JSON methods but did not produce verified fixture JSON, so request-size
discovery did not run. Expanded diagnostics shipped in [#2284](https://github.com/BashfulBits/city-meeting-podcasts/pull/2284).
The NVIDIA follow-up exposed runner-specific Unicode line splitting: discovery now frames SSE
as bytes before UTF-8 decoding, with real-Requests regression coverage and bounded byte/framing
diagnostics for the next canary (review/48, runner decoding correction, 2026-10-12).
Run 38293878784 verified all four NVIDIA methods and confirmed the decoder diagnosis. NVIDIA
new-route input/output discovery now reuses shared chat usage and exact size-refusal parsing;
combined-count semantics and undocumented providers remain deferred (review/48 parser follow-up).
Run 38296813993 verified 750,001 input tokens. Its follow-up preserves provider-count correction
at the input ceiling, recognizes the captured exact refusal wording in the shared parser, and
uses output control v2 with an explicit long sequence; existing budgets and combined-axis gates hold.
Run 38301430270 verified 24,576 output tokens but input retrieval failed at accepted API sizes.
The maintainer approved measuring new-route API input admission from consistent provider usage
and reporting sentinel accuracy separately. Manual all/input/output selection gives output its
own bounded session; configured-route calibration and recurring-discovery gates are unchanged.
Approved output early-stop follow-up (2026-10-13): route-scoped minimum generation for the
verified NVIDIA-hosted Lightning deployment, separate probe control identities and explicit
stopping diagnostics; actual output counts, verified fixture text and budgets stay binding.
Approved streaming follow-up (2026-10-13): incremental discovery-only SSE with 64-MiB stream /
4-MiB assembled bounds, final usage and existing cancellation/pause budgets, initially scoped to
the verified hosted Lightning route. This advances onboarding caps, not recurring maintenance.
The later [workflow run 38249673545](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/38249673545)
verified `json_schema_relaxed`; other methods hit the bounded event-data limit. Its six size probes
had no usable completion counts or finish reasons, so it established no request-cap bracket. This
high-first search follow-up was intended to make the next authorized run explore useful input sizes;
at that point, broad scheduled discovery remained gated on review of successful first-route evidence.
The maintainer superseded that activation gate on 2026-10-14; see the current decision below. Combined-cap
configuration remains gated on its separate schema design.

After [workflow run 38271477606](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/38271477606)
hit five 120-second response deadlines at the next larger input size, the maintainer approved a
600-second hard deadline for new-route discovery calls. Timeouts remain inconclusive, and the
existing 20-minute candidate session can stop the five-call escape sequence early while retaining
partial evidence. Configured-route calibration keeps its separate 120-second deadline; details are
recorded in review/48 §8.13.1.

The offline foundation shipped in [PR #2273](https://github.com/BashfulBits/city-meeting-podcasts/pull/2273)
and report/retry/workflow integration shipped in [PR #2275](https://github.com/BashfulBits/city-meeting-podcasts/pull/2275).
New reachable candidates receive bounded size discovery, the issue reports source claims and
measured brackets, and an authorized `/apply` can queue an authenticated next-day retry without
provider calls. Before a new provider's free route is added, §8.13 requires this suite's evidence to
inform the proposed route values; unresolved axes need sourced maintainer input or `test again`.
Pure adapter tests cover supported axes; unsupported refusal/combined semantics remain explicit.
The 2026-10-14 decision below supersedes the earlier manual-only activation state for qualifying
input discovery. A single successful authenticated discovery run supplies cap evidence. Configured
routes are re-measured weekly under [review/54 §8.14](54-provider-limit-characterization.md)
(approved 2026-11-21; implementation pending). Implementation of the reviewed route-value projection is tracked in
[#2271](https://github.com/BashfulBits/city-meeting-podcasts/issues/2271).

### Explicit quota pools and request-cap configuration — L1 (2026-10-11)

Separate bounded design from review/48 maintenance and deferred empirical characterization.
Represent model-specific and shared account/project/provider quota pools explicitly; routes may
reference all applicable pools. Support RPM, TPM, RPD, TPD and tokens per billing month, with exact
count/reset semantics and unknown versus absent provenance. Configure route input/output/combined
request caps separately. Audit current routes' sources/scopes with maintainer confirmation where
unknown, preserve existing values and runtime adaptation during migration, and make v2/Python
enforce the same canonical configuration. No empirical refill redesign or production tuning is
a prerequisite. Mature file/schema/compiler/migration/parity contracts to L3 before implementation.

### Review/51 P1 backfill recovery (#2409) — L3

Maintainer approved evaluator-only bounded retries, quota-reset resumption, route cooldowns and
original provider-error visibility on 2026-10-12. Exact implementation and test scope is in
[review/51](51-unexpected-body-remedy-flow.md#p1-backfill-recovery--l3-approved-2026-10-12-2409).
Preserve existing results, shared quota accounting, production headroom and all model settings.
Implement as a dependent PR on #2277; human merge and later operational handoff are separate.
Implementation prepared in [#2410](https://github.com/BashfulBits/city-meeting-podcasts/pull/2410).
The parent changelog conflict is resolved; both entries use current main's fragment convention.


Review/48 output-discovery diagnostic follow-up: a direct 55,296-token probe ended its HTTP
stream at 250.581 seconds without complete SSE terminal evidence. Retain bounded terminal
state in the existing failed preview to distinguish missing DONE, finish, usage and a partial
frame; no algorithm, timeout, production admission or maintenance-scope change. The verified
NVIDIA-hosted Lightning output lower bound is 36,864, with no refused upper bound.

Review/48 cancellation-safe discovery diagnostics are maintainer-approved: preserve bounded,
payload-free streamed child progress at the unchanged hard deadline. The repeated 55,296-token
probe timed out locally and establishes no upper bound. Search budgets/admission and Deferred
maintenance scope remain unchanged.

Review/48 approved L3 output-search refinement: one fresh lower check plus re-test of any
genuine refused upper, replacing two identical output baselines. Recent time failures guide
smaller retry targets without becoming cap evidence; insufficient remaining session time stops
before admission. Input/combined contracts and all budgets stay unchanged. See review/48.

Review/48 output diagnostic evidence: cancellation-safe progress showed ongoing streamed
response processing near the 600-second stop. A separately approved 1,200-second direct
diagnostic at the same 55,296 size then received a hosted-route SSE `Internal server error`
at 600.298 seconds. This is not a size refusal; retain the verified 36,864 lower bound and
unknown upper bound. No production timeout or search-policy change; see review/48's record.

A subsequently approved direct 46,080-output-token probe completed in 530.423 seconds with
provider usage, length finish and fixture verification. Review/48's verified hosted-route output
lower bound is now 46,080; numerical upper bound and 0.5% convergence remain unknown.

Efficient review/48 output search shipped in #2424. Its bounded direct local verification used
one 46,080 baseline and admitted 50,688 next, then deferred a third call before admission due
to insufficient session time. The local verified lower bound is 50,688; the numerical upper
remains unknown. These local diagnostics are not authenticated GitHub-history authority or
production limit changes; the separate GitHub canary remains.

Review/48 maintainer-approved timing extension: one-hour candidate discovery sessions, at most
two hours of discovery work per run, and three-hour enclosing manual-discovery workflow timeout.
Ordinary reconciliation remains two hours. Per-call 600 seconds and all numeric quota/token/call
ceilings remain unchanged; checkpoint elapsed time still binds. See review/48.

Review/48 discovery per-call deadline now aligns with v2's 720-second default; manual
`discovery_axis=all` covers input/output and both combined searches within existing budgets.
Operational timeouts remain separate from verified numerical size refusals.

Discovery pause failures retain allowlisted control operation, HTTP status or transport class
and chained exception class in the existing stop reason, excluding URLs and response bodies.
This approved diagnostic change uses discovery.py and its tests only; no control retry or
provider call is added. The approved combined-axis contract below resolves the earlier
consumption-versus-reservation question and requires filled-output generation proof.

NVIDIA new-route discovery enables both combined-token request mixes using provider input
plus requested output, filled-output proof and explicit summed-context refusals. Clipped/early
output remains diagnostic; no automatic runtime cap changes. See review/48 approved contract.

Approved discovery recovery fixes preserve compatible provider-count calibration across resumed
searches, recognize exact token refusals with harmless request-shortening advice, and keep both
ends of redacted errors within the same preview ceiling. Pause-control POST transport failures
get at most one immediate retry; provider submissions/admission/reservations and HTTP failures
do not retry. File plan extends existing discovery/rules/probe/pause client and corresponding
tests. A second control failure still stops safely; no cap/Worker schema/production config change.

New-route discovery uses a shared chat response interpreter before optional provider extensions,
without requiring route-specific parser registration. All four axes are attempted; actual counts,
consistent usage arithmetic and explicit summed refusals remain proof requirements. Unknown API
formats stay inconclusive. Transport/auth formatting and minimum-output/streaming capabilities
stay provider-owned and are never guessed. Parser identity gains shared-chat-v1 fencing. Existing
reconcile/rules modules and discovery tests implement this approved generalization; no runtime
config/cap changes. Selected small unconfigured diagnostic candidate: NVIDIA nvidia/mistral-nemo-minitron-8b-8k-instruct,
currently catalog-listed, with an 8K model context claim to verify, not a proven route cap.

### Review/51 P1 six-model completion — L3

Maintainer discontinued Gemini 3.7/3.8 evaluation on 2026-10-13 because daily quotas are too low.
Keep historical observations; complete only the other six models (678 questions), with existing
attempt limits and production headroom. Contract: review/51, P1 six-model completion.

The maintainer subsequently authorized five immediate additional retries on each of the
five remaining GLM/Sol pairs (25 attempts total). The one-off manifest/pair-bound allowance
supersedes the daily evaluator cap only for those pairs and does not refill at midnight.
Contract: review/51, P1 immediate five-pair retry allowance. Production quotas remain intact.

### Review/51 full body-selection comparison — L3

Maintainer approved the corrected 60-recording ownership prompt for six models on2026-10-13,
with three retry rounds. Use the L3 body-selection contract in review/51, reuse official
evidence and approved dispositions, and keep gold/proposals out of model input. No production
activation;360 first answers, bounded retries, shared quota accounting and retained history.


Review/51 evaluation call priority — L3 approved2026-10-13: reserve two of three
contested call slots for the older comparison until it finishes, borrowing unused slots
while it waits on provider cooldown/capacity. Persist allocation across resumes and
retain all approved retry/deadline limits; see the scoped contract in review/51.


Review/51 Groq evaluation expansion — L3 approved2026-10-13: add GPT-OSS120B high
and Qwen3.8-27B high to the frozen60-recording independent body-selection comparison,
480 total answers. Preserve the older run's priority and existing deadlines/limits;
local capability overrides and daily-token headroom only, no production activation.


Review/51 patient evaluation timeout extension — L3 approved2026-10-13: raise only
the existing600-second patient evaluation requests to900 seconds,950-second case
deadlines and covering provider leases/horizon guards in both active experiments.
Preserve original run deadlines, inputs, answers, quotas and retry allowances.
Resume between provider calls from tested code; see review/51's timeout extension.


Review/51 temporary coordination bypass — L3 approved2026-10-13: allow the existing
bounded evaluations to use local CAS accounting while the Worker capacity/pause service
is unavailable. Retain retry caps, original horizons and one shared call lock. Qwen
remains held without verified token capacity. Explicit default-off evaluation flag only;
production usage visibility is unavailable and must be disclosed. See review/51.


Review/51 Qwen bypass hold removal — L3 approved2026-10-13: remove the explicit
Qwen outage hold from the active comparison. Apply the same local token cap/reserve
and request controls as GPT-OSS, with production Worker usage unknown during bypass.
Preserve original retries/horizon; no manual unblock at the next capacity window.


Review/51 Groq provider-authoritative stop — L3 approved2026-10-13: the maintainer
directed continued Qwen/GPT-OSS evaluation until each route's first new provider429,
then a durable evaluation pause. Bypass only their local daily-token gates; retain
all other controls, original call caps/horizon and immutable actual usage. No
production changes. Contract and scope: review/51.


Review/51 feed-context diagnostic — L3 approved2026-10-14: separate14-call comparison
of explicit membership policy vs existing-feed title examples for one Dallas Bond
Streets recording; no production changes or rearming original Groq pauses. Retain
and repeat the seven-model common-question/21-pair audit after final results.


Review/51 prompt optimization — L3 approved2026-10-14: three general prompts,60
recordings, Sol/GLM Flash/DeepSeek V4.1 Flash (540jobs); three pairs per prompt.
Separate shared wrong agreements, extra/missing feeds and disagreements. Durable
workspace and remote checkpoints; no activation or old-controller restarts.

A further approved review/48 direct output session revalidated 50,688 and verified 52,992,
then deferred another call before admission. The local lower bound is now 52,992; upper bound
and true-cap convergence remain unknown. No production changes or authenticated workflow
history claims; see review/48's execution record.

The subsequent bounded local output session verified 54,144 after one 52,992 revalidation,
then deferred further admission. This is the current local lower bound; numerical upper and
true-cap convergence remain unknown. No production publication or GitHub-history authority.


Local one-hour output search after #2426 verified 54,720 completion tokens, then preserved
two streaming deadline failures as inconclusive. Four calls completed within the session;
`output_time_limited_lower_bound` leaves the numerical upper unknown. See review/48 evidence.

Explicit manual discovery selections now retain terminal eligibility evidence even without a
retry receipt. Absent, ignored, configured or unverified-free selections make no size calls;
artifacts report the reason rather than silently succeeding empty. Existing reconcile/tests
and lifecycle docs implement this reporting fix; free-route gates remain unchanged. Run
38583807252 skipped the small Minitron route because current Build Catalog lacks free evidence.


Review/48 discovery convergence correction (2026-10-14, implementation in progress):
the maintainer approved measuring generated-token capacity independently of prescribed output
text. Shared chat interpretation retains consistent provider usage and length termination, with
full requested-output completion still required for combined reservation proof. Approximate
size refusals guide search but never supply exact upper bounds; clipping, daily exhaustion and
finite per-axis time escapes remain explicit partial results. Local configured-route diagnostics
exercise the same engine without adding recurring configured-route maintenance. See review/48's
local convergence contract and evidence; broader characterization stays Deferred under #2264.


Review/48 seeded-discovery follow-up (2026-10-14, implementation in progress): authenticated
Liquid canary passed all axes with lower bounds, but NVIDIA GPT-OSS-20B exposed negative-budget
errors and natural output stopping, reproduced locally. The maintainer authorized shared
smaller-input/output recovery and exact-match LiteLLM published input/output starting hints,
reported separately with package version. No hint, early stop or computed negative budget
establishes a numerical refused bound. Scope and acceptance are recorded in review/48.


Review/48 generation-fixture floor correction (2026-10-14, implementation in progress): the
post-#2437 NVIDIA workflow found input/output/input-heavy combined lower bounds but exposed
an output-heavy 79-token prompt reservation. The maintainer approved preserving the existing
generation-prompt floor, padding edge-case coverage and broader bounded local provider checks.
This changes probe construction/recovery only; no production job margin or route cap changes.
See review/48's reproduction, file plan and acceptance contract.

Review/48 combined proof clarification (maintainer approved 2026-10-14): length replies with
at least the requested output prove the requested combined reservation; actual usage remains
separate, and clipped/naturally stopped replies do not establish that proof.

Review/48 varied-output follow-up (2026-10-14, implementation in progress): local shared-fixture
comparison reached 4,096 generated tokens on NVIDIA using varied numbered rows. Fence changed
output and combined history, preserve input-only evidence, and retain negative-budget errors as
non-numerical guidance. No production caps, timeout changes or maintenance promotion; review/48
owns the file plan, acceptance and diagnostic evidence.

Review/48 input-first refinement — L3 approved 2026-10-14: prioritize the input boundary, retain
actual passing counts separately from calibrated estimated rejected sizes, and replace normal
output/combined maximum searches with bounded supporting examples. Local NVIDIA plus a second
provider validation precedes push. Full optional selected-axis searches and runtime caps remain
unchanged; see review/48's updated contract.

Review/48 automatic new-route input discovery — implementation in progress (2026-10-14): the
maintainer approved running the input search automatically during the weekly full reconciliation
when a newly found free route passes reachability and structured-output checks and its AA score is
strictly above GPT-OSS-120B. Missing/equal/lower scores defer discovery. Existing exact-identity
history prevents automatic duplicate spending; another attempt remains maintainer-reviewed.
Provider-neutral parsing, v2 pause, provider quotas, and no automatic YAML writes remain binding.
Capacity is three new-route sessions per weekly run, each capped at 96 calls, 16,777,216 input and
1,572,864 output tokens, and 90 minutes; shared caps are 288 calls, 50,331,648 input and 4,718,592
output tokens, with a five-hour weekly Action limit. Configured-route scans are a separate pending
request and are not included. See review/48's activation amendment.


### R2 lease-read scan bound — Shipped, PR #2488 (2026-10-19)

Operational H14/H19 follow-up; no strategic queue change. The
[R2 Class B audit](r2-class-b-usage-audit-2026-10-18.md) reproduced `max_scan=2` issuing 100
lease probes when all claims were denied. Internal workers also derived an effectively unlimited
scan cap from their unlimited claim count. The prepared fix counts actual claim attempts, defaults
internal workers to 256 probes, and advances adjacent matrix windows by Actions run number.
Unvisited work stays queued; CAS ownership and artifact recipes are unchanged. Regression tests
cover real terminal/live-lease reads, no-work runs, override precedence, and stable-queue window
coverage. Deployment and live read/completion verification remain pending; no pipeline-version
bump, artifact invalidation, or catalog backfill. See the audit's R2B-01 follow-up. Merged in
PR #2488 (2026-10-19); live read reduction is measured from the bucket metrics, not asserted here.

### Terminal lease suppression in the discovery scan — Shipped (2026-12-04)

Operational H14/H19 follow-up; no strategic queue change. R2B-01 bounded the probes but left the
cause: the manifest-derived candidate list still contained episodes whose lease was already terminal
at the current recipe, so every worker paid a Class-B GET to re-learn a rejection it could never act
on. A terminal settle (worker failure path, reaper completion) now records the item in a derived,
per-recipe snapshot (`work-suppression/<pipeline-version>/bucket-<n>.json`, 64 buckets, same hash
family as the active-lease index) and discovery drops those items before the claim loop; refusals
(`claim(..., suppress_refusals=True)`) seed the same snapshot, so the pre-existing failed/done
population is learned rather than backfilled. It is not claim authority: entries are written only
after an authoritative terminal read, the GET/CAS before a real claim is unchanged, the read path
fails open, an operator requeue deletes the entry, and a recipe-keyed namespace plus a short bounded
expiry (7 days, re-suppressed on the next refusal) repair drift. Reading is a pure scan of the 64
buckets — no lease reads and no writes — and aged-entry pruning rides the next write of a bucket, so
a scan never mutates coordination state and the snapshot stays bounded without a sweep. The run
summary reports `suppressed`. No pipeline-version bump, artifact invalidation, or catalog backfill.
The done-lease *adoption* follow-up this section named has since shipped (next section). See the
audit's R2B-02 implementation amendment.

### Record-authority work-lease completion — Shipped ([#2991](https://github.com/BashfulBits/city-meeting-podcasts/pull/2991), 2026-12-05)

Operational H14/H19 follow-up closing the done-lease half of R2B-02; no strategic queue change. A
2026-12-04 audit (`audit_work_leases.py --states done`) found ~1,167 episodes whose lease was
terminal `done` while the records still queued the work — and adoption, the only cheap repair, runs
inside a *claimed* run, which `claim()` refused at that recipe, so an operator requeue was the sole
exit. Cause: finished-ness lived in two unreconciled places. The worker's success path never wrote
`done`, so the reaper inferred it from artifact presence alone; when a transcript-record push was
lost (GH#833 / a GH#1019 batch flush failure), the artifact stayed while the record did not, and the
reaper settled `done` for an item the records still called queued. The R2B-02 suppression snapshot
then hid those items from the very scan that could repair them.

The rule is now **the record decides**. A worker settles `done` only after its transcript batch
flush confirms the record push (`external_worker._settle_claim_lease`), and `reconcile_compute`
passes `manifest_pending` (from the reconciled records) to both sweeps: with the item still queued,
a visible artifact is not completion, so an expired lease is handed back `queued` for adoption
instead of settled `done`, while a live holder is left alone. `claim(adopt_terminal=True)` is the
converse — a same-recipe `done` lease never blocks a candidate the records still queue, so adoption
re-pushes the missing record with no operator action — and `load_suppression(...,
states={"failed"})` keeps the snapshot from hiding that drift (a `failed` attempt remains a
completed attempt and is still skipped). The snapshot is now `failed`-only: a `done` settle writes
no entry, so the `done` population the scan no longer reads stops being written and older entries
retire on read and are pruned by their bucket's next write. `gc_audio.py` reopens a settled lease when it deletes the
transcript that verdict was inferred from. This also clears the ~3,100 orphaned `leased` leases held
by already-finished items, which the candidate-only sweep never reached. No pipeline-version bump
and no artifact invalidation: stuck items repair on their next claim — adoption where the transcript
survives, re-transcription where the GC already removed it.

Post-fix census (2026-12-05, both dispatched from `main` with the census mode shipped in
[#2992](https://github.com/BashfulBits/city-meeting-podcasts/pull/2992) — `audit_work_leases.py
--states done` plus its `compute reconcile --dry-run`):
[run 47460614186](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/47460614186) at
01:20Z and
[run 47524156702](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/47524156702) at
13:58Z, 12.6 h apart and either side of the first scheduled ASR run on the merged code.

| `done`-lease bucket | 01:20Z | 13:58Z |
|---|---:|---:|
| manifest done + artifact yes + current recipe | 9,587 | 9,603 |
| manifest queued + artifact **no** + current recipe | 1,208 | 1,146 |
| manifest queued + artifact **no** + `provider-align:7` | 456 | 467 |
| manifest queued + artifact **yes** (adoptable) | 47 | 40 |
| manifest queued + artifact **yes** + `provider-align:7` | 2 | 6 |
| manifest done + artifact **no** | 107 | 107 |
| `MISSING_FROM_MANIFEST` + artifact **no** + recipe 3 | 58 | 58 |

Ledger totals `failed`/`done`/`leased`/`queued`: 3,387 / 11,475 / 3,032 / 5,033 at 01:20Z and
3,387 / 11,437 / 3,026 / 5,078 at 13:58Z.

The record-drift population is shrinking without operator action and `failed` is flat, which is the
acceptance shape: no new failures, no suppression of the drift. The dry-run reconcile sees no
expired lease in either snapshot (`0 leased (0 expired)`, 0 budget reservations) and went from
`0 requeue, 7 settle (6 in-flight)` to `1 requeue, 0 settle (2 in-flight)` — the reaper no longer
settles items the records still queue. The 2026-12-05 08:15Z run, the first on this code, finished
7 transcribe items and 1 align adoption with `failed: 0`, its `suppressed` counter counting only
`failed` entries.

Remaining backlog and its limiter: ~1,619 items still queue with no artifact and need real
re-transcription (1,146 current recipe, 467 `provider-align:7`, 6 recipe 3), draining at roughly 60
items per 12 h on the current three-transcribe-slot matrix — each item takes 3,500–6,500 s of
wall clock for a ~3.3 h meeting, one at a time per slot. At that rate the backlog takes on the
order of two weeks, so **capacity, not correctness, is now the binding constraint**: raising the
transcribe matrix past its documented three-slot hold is a maintainer decision, as is any bulk GPU
spend. The 107 `manifest=done, artifact=no` and 58 `MISSING_FROM_MANIFEST` rows are unchanged in
both snapshots; both are diagnosed below, and neither is a record claiming a missing object.

### Residual done-lease census: both populations diagnosed (2026-12-05)

Operational follow-up; no strategic or pipeline change, and no repair applied. The census detail
mode shipped in
[#3007](https://github.com/BashfulBits/city-meeting-podcasts/pull/3007) (`--only` bucket filter,
plus source/record/object existence per row) separates the two static buckets the post-fix census
left: neither needs a pipeline repair.

Third census
([run 47536674023](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/47536674023),
15:31Z, dispatched from the #3007 branch): `failed` 3,387, `done` 11,440, `leased` 3,023,
`queued` 5,078 — 3 leases settled normally against the 13:58Z snapshot, the two buckets
unchanged. All 165 detailed rows are `>30d` old.

* **107 `manifest=done + artifact=no` are duplicate feed views, not missing objects.** For every
  one of the 107 both `record_key_exists` and `record_words_key_exists` are true, and the
  record's transcript key carries a *different* source prefix than its lease: 80 under
  `43663bc4511b`, 27 under `f9afe970563e` (lease source `fe4d235eef5a`). Stage 2 coalesces
  duplicate stable-meeting views onto one canonical source (`AudioArtifactCache` keyed by
  `(provider, uid)`) and writes the transcript there, but a work lease is keyed
  `work-leases/<source_key>/<uid>.json` per feed view. Discovery lists only the lease's own
  source prefix, so a non-canonical view cannot see its artifact and the census labels it
  `artifact=no`. The manifest verdict is consistent (`transcript-asr`, recipe 3, no provider
  entry: 106 rows carry no `selection`, 1 is `asr`); nothing is missing and nothing is blocked.
* **58 `MISSING_FROM_MANIFEST` are intact history under a source key the config no longer
  produces.** All 58 have `record_exists`, `record_key_exists` and `record_words_key_exists`
  true, with their transcripts listed under the retired prefix, and `0134e94361a5` matches no
  configured source (42 sources; `source_key` is `sha1(provider + source JSON)[:12]`, so a source
  edit or a retired city changes it). Their leases are inert: the manifest is rebuilt only from
  configured sources, so no sweep derives these keys and no view serves them.

The census `artifact` column is a *computed-recipe prefix* check, not a
record-referenced-object check: `artifact=no` on a `done` row means "no object under the lease's
own source prefix", while the detail row's `record_key_exists` is the object check.

Proposed repair (one change, both populations), not yet applied:

1. Key the Stage-2 lease by the canonical meeting / source family instead of the per-view
   `source_key`, so duplicate views share one lease (and one ledger entry) with the work that
   actually runs.
2. Prune terminal (`done`/`failed`) leases whose `source_key` is unconfigured — a dry-run-first
   operator command beside `compute reconcile`; never touch `leased` leases, records or artifacts
   (retired-source history is retained deliberately; another configured source may still reference
   the same objects).
3. Census/report follow-up: read the artifact column from the record's referenced key, so a
   duplicate view and a retired source both report `artifact=yes` instead of a false miss.

Neither population costs a scan probe: their leases are terminal and both sweeps reach candidates
only from the configured-source manifest, so this is ledger litter, not blocked work.

### Scheduled workflow reliability follow-up (2026-10-19)

Operational repair for runs `39281744190`, `39305567571`, and `39306727062`: H15 deduplicates
shared-source samples before limiting, scores generated artifacts locally, and persists completed
sample evidence incrementally under a ten-minute per-sample POSIX signal budget. Native inference
may delay signal delivery; the existing Actions timeout remains the outer bound. Judge-audit sync
uses relative paths and retains items/answers ownership. Retirement control reports sanitized
operation/status/category diagnostics and retries only idempotent pause/resume/status transport
failures once. No admission/reservation retries, pipeline-version changes, automatic backfill, or
roadmap sequencing changes are introduced.

### H15 review-ledger recovery (2026-12-09)

The 2026-12-07 H15 batch (#3038–#3050) failed to ingest because an evaluation run with B2
credentials but no R2 credentials wrote its samples to the rollups mirror while the resolver read
the R2 CAS ledger, and the mirror had separately been overwritten with a thin two-sample view.
Reads now union the two stores and mirror writes merge-push; `transcript-quality merge-ledger`
unions recovered evidence into the ledger, `package-review` refuses a non-CAS store, the sampler
skips sample ids from the ledger union, and the resolver accepts explicit `review_issues` (closed or
previously failed issues) while commenting a hard ingest failure on the issue exactly once. All 13
checked decisions were recovered on 2026-12-09 ([run
48386696575](https://github.com/BashfulBits/city-meeting-podcasts/actions/runs/48386696575)). No
pipeline-version change and no backfill: existing decisions are untouched, and only evidence a store
had lost is re-unioned. Details in [review/12 §H15](12-hardening-and-efficiency.md#h15--transcript-quality-metric-periodic-caption-trust-scoring).

Judge-contract prerequisite under review (2026-10-20): the maintainer authorized direct
route evaluations through the production parser and typed per-kind reply fields before
PR7 calibration. Parsed sibling decisions remain usable independently of quote quality;
adjudicator evidence remains required. See review/53 and evals/judge for the scoped change.
No task graduation, production recovery, or calibration thresholds are implied.

[PR #2514](https://github.com/BashfulBits/city-meeting-podcasts/pull/2514) contains this
judge-contract prerequisite and compact first-200 evaluation results. Matched JEV-panel analysis
is recorded in the
[panel report](../evals/judge/results/2026-10-20-typed-chat-contract-evidence/JEV_PANELS.md):
both retained panels accept 16 positives and zero negatives on 53 definite selection-set labels
at the 0.5 reference cutoff. Independent adjudicator counterfactuals retain an observed false
positive. The maintainer-approved automatic-resolution workflow remains shadow-only and separate
from PR7 population calibration; terminal schema/ID failures are retained rather than resampled.


### FFmpeg host ABI repair (2026-10-21)

Operational repair, with no roadmap sequencing change: failing CI and R7 runs selected Ubuntu
26.04 through `ubuntu-latest` and could not install `libvpx9`. CI's test job is already pinned
on main; the remaining host consumers and the source-build job now pin `ubuntu-24.04`, matching
the existing vendored FFmpeg bundle and audio-runner container's noble codec/TLS ABI.
Workflow contract tests guard the build/consumer alignment. The FFmpeg URL/checksum, container
digest and pipeline versions stay unchanged; stored artifacts are retained without backfill.

Judge recovery step 3 (2026-10-23): [fresh bounded revalidation](evidence/2026-10-23-judge-recovery-revalidation.md)
rebuilt the proposal from 32 changed sources. The maintainer approved and the agent completed
archive/removal of 6,665 stale or stale-dependent judgments and 42 pending references, with zero
skips and verified readbacks.
JEV rows, original calibration rows, six newer paired cases and unknown-provenance pointers
were preserved; all workflow states were restored after the approved maintenance window.
Scheduled shadow collection has resumed; PR7 measurement remains separate and authority unchanged.

Maintainer-directed judge recovery (October 26, 2026 Central): calendar finalization defers
only the affected source after exhausted transient remote reads, preserving the remote catalog
and continuing other sources. No judge policy, quota, or artifact version changes.

### Review/51 manual remedy publication — implementation in PR #2541

The maintainer selected Flash + DeepSeek as the initial filter and explicitly approved bounded
production PR/issue creation with human merging. Exact validated agreement may propose a PR;
disagreement or completed contract failures go to human issues. Transport, capacity and unknown
requests remain recoverable. No automated adjudicators, automatic remedy merges or qualified
alias actions are enabled. The hash-bound manual permission does not assert AA/holdout qualification.

Implementation, retained evidence, accepted limitations and operational closeout are recorded in
[review/51](51-unexpected-body-remedy-flow.md#current-adoption-and-evidence).
[Experiment instructions](../evals/remedy/EXPERIMENTS.md) cover clean-checkout rescoring, deterministic
packet reconstruction and additional models. Generated packets/reports and run-specific recovery
helpers remain local/ignored. The implementation is not Shipped until PR #2541 merges; deployment
and an observed production cycle remain to verify. No new bakeoff or judge-league gate is required.

### Workflow failure signal and deferral classification — 2026-12-08

Operational repair after the 2026-12-05 run list. In four days the repository recorded 20 zero-job
`startup_failure` runs (GitHub began blocking `pull_request_target` in public repositories on
2026-12-02, and every merged PR then failed to start), three red `/apply` runs that were designed
deferrals rather than faults, one ASR shard reported as failed after a runner reclaim, and 166
`skipped` runs against 5 real failures.

`workflow-health.yml` with `scripts/workflow_health.py` reads the Actions API daily and reports
only runs that executed and failed, grouped by (workflow, branch), in one rolling
`Workflow health` issue that closes when the window is clean. Failures on merged/closed PR
branches are counted but excluded, later successes on the same branch mark a row `recovered`,
and runs past the 40-lookup cap are marked unchecked instead of showing a bare dash;
`skipped`/`cancelled`/`neutral` are counted and named but never filed. Operator commands exit 78 (sysexits `EX_CONFIG`) for a designed
deferral and 1 only for an unexpected failure, which the workflow maps to a warning. A bare exit
143 is a runner reclaim, annotated rather than failed, in both heavy lanes. `tests/test_workflows.py`
guards the `pull_request_target` trigger repo-wide.

No pipeline version, artifact, catalog record, or ROADMAP sequencing change; nothing is backfilled.

### Granicus multi-view duplicate clips (GH#3399)

Fort Worth board feeds share one source key across five configured `view_id`s. Granicus lists
some clips in both view 5 and view 9 with different full `MediaPlayer.php` GUIDs, so
`GranicusProvider.fetch_episodes` persisted the same recording under two UIDs. Listings now
dedupe across views by clip identity (`_video_identity`: `host`, `clip_id`) and keep the first
view's row. `scripts/prune_duplicate_uids.py` groups duplicate candidates by recording identity
as well as exact GUID, keeps the live UID, and derives live UIDs across every feed sharing a
source key; conflicting feed mappings are skipped rather than guessed. No pipeline-version
change and no automatic backfill: existing duplicate records are removed by a manual
`prune-duplicate-uids.yml` run on `main`. **Residual cleanup (2026-12-29):** the prune workflow
gained the opt-in `resolve_unlisted_dups` input (`--resolve-unlisted-dups`) for duplicate pairs
where neither UID is in the live listing: it keeps the record with the most retained work
(non-empty derived blocks plus judging subjects; ties keep the lowest UID) and carries the rest
onto it. `scripts/reparse_legacy_minutes_rosters.py` (with the manual `reparse-legacy-minutes-rosters.yml`
workflow, apply only from `main`) repairs records with an explicit older `minutes_roster.status`
from the stored minutes text only (no fetch or OCR): it re-parses when the current extraction is
usable, otherwise clears the stale roster and votes and marks `unverified@<version>`, then restamps
the completion marker. `merge_preserving_foreign` keeps remote's minutes blocks, artifact links,
and `minutes_text` marker when remote carries a newer roster parser version, so a stale audio
snapshot cannot undo the repair after its lock releases. Both tools are dry-run by default,
require `--apply`, and write under the per-source record write lock against a fresh remote
snapshot.
