# review/74 — Feed-health design and update log

**Status: LIVING reference — started 2026-12-21.** This is not a development breakout and does not
introduce work. It records the as-built feed-health system for operators and agents, and owns the
[update log](#8-update-log) that tracks future changes to the feed-health process and to the
processing tasks whose persisted output its checks inspect.

Related design and history: [`review/11`](11-technical-design-roadmap.md) H4 (canonical catalog
entry), [`review/12`](12-hardening-and-efficiency.md) §H4,
[`review/37`](37-stale-feed-lifecycle-and-provider-migration.md) (stale-feed lifecycle),
[`review/20`](20-timeline-audio-integrity-repair.md) (timeline/audio integrity and repair),
[`review/29`](29-agenda-text-extraction.md) §8 (terminal agenda rejections),
[`review/51`](51-unexpected-body-remedy-flow.md) (unexpected-body remedy), and
[`review/62`](62-agenda-grounded-provider-chapter-titles.md) §13 (embedded chapter sync).
Runtime behavior is authoritative in the source listed in §1; if this summary and the code
disagree, the code and the owning design docs win, and this document should be corrected.

---

## 1. Source files

- `scripts/audit_feeds.py` — CLI entrypoint, canonical-state pull, finding gate, and GitHub issue
  reconciliation for the consolidated, per-slug, and stale-cohort models.
- `citypods/audit.py` — pure check functions, orchestration (`audit_city`, `audit_all`),
  archive-diff triage, timeline diagnostics/classification, and cross-source audio reconciliation.
- `citypods/audit_confirm.py` — confirm-before-open gate for transient-prone checks.
- `citypods/stale_hints.py` — no-extra-network hints linking a stale/soon-stale feed to unmatched
  provider rows that probably replaced it.
- `citypods/embedded_chapters.py` — `audit_episode_sync` for MP3/ID3, JSON, notes-TOC, plan sync.
- `scripts/remedy_commands.py`, `scripts/remedy_unexpected_bodies.py`,
  `citypods/audit_remedy.py`, `citypods/remedy_dispositions.py`, and
  `citypods/feed_yaml_edit.py` — `/remedy` validation and automated unexpected-body remediation.
- `scripts/stale_commands.py` — `/stale` command validation and lifecycle YAML edit planning.
- `scripts/check_new_feeds.py`, `.github/workflows/new-feed-audit.yml` — the pull-request check
  on newly added feeds (§2.1).
- `.github/workflows/audit.yml` — daily/manual feed-health workflow.
- `.github/workflows/commands.yml` — `/stale` and `/remedy` slash-command jobs.
- `.github/workflows/remedy-unexpected-bodies.yml` — workflow-dispatch-only remediation worker.
- `ARCHITECTURE.md` — ops/QA and remedy architecture notes.

Run locally without writes (still reads local/canonical state as configured):

```bash
PYTHONPATH=. python scripts/audit_feeds.py --dry-run --city arlington-tx
```

Useful flags: `--enclosures` (HEAD-probe newest enclosures; slower), `--meetings-urls` (one HEAD
per unique city meetings URL), `--timeline-diagnostics <path>`, `--persist-timeline-integrity`
(with `--timeline-repair-min-delta` and `--timeline-repair-cohort`), `--timeline-finding-min-delta`,
`--unexpected-body-evidence <path>`, and `--issue <number>` (scope to sources affected by an issue).

---

## 2. End-to-end run

1. **Workflow setup.** `audit.yml` checks out the repo, installs pinned Python dependencies and the
   pinned static FFmpeg/ffprobe bundle.
2. **State and scope.** `audit_feeds.py` loads site/city config. A `--city` run filters to that
   city/entity and sets `audited_slugs`; an unscoped run evaluates every configured feed. It pulls
   the canonical append-only record store from storage (`pull_canonical_state`). If the pull
   restores no `sources/<source_key>/episodes.json` for an audited source, `close_allowed` is false
   and closing checks that read records is skipped (`SKIP-CLOSE`) instead of reading an empty state
   as "all clear".
3. **Audit.** `audit_all` loads records and `run_history.jsonl` per unique source key and invokes
   `audit_city` with one provider fetch per city. Most checks are pure functions over the fetched
   episodes and persisted records; `--meetings-urls` enables live meetings-page probes,
   `--enclosures` enables live enclosure probes, and `--timeline-diagnostics` enables the live
   audio-duration probes. Without a diagnostic/manual flag the scheduled run still does offline
   structural and stored-field checks. Findings carry `(slug, check, severity, message)`; synthetic
   slugs such as `(all)` or a provider name are used by aggregate checks.
4. **Aggregate pass.** After `audit_city`, `audit_all` runs cross-source audio reconciliation, folds
   `view-cap` findings to one finding per provider, emits project-wide `dead-audio` and
   `deferred-audio` findings, appends `provider-errors:<provider>` findings from `run_history`,
   and (when `--meetings-urls` is set) probes each unique meetings URL once.
5. **Gate.** With `--confirm-findings` (the workflow always passes it),
   transient-prone checks must have been bad on an earlier run at least 12 hours before a *new*
   issue opens. Existing open issues keep updating and are not held by the gate.
6. **Reconcile.** Findings are matched to open GitHub issues by hidden markers, not titles, and
   grouped into consolidated issues, per-slug issues, or stale-lifecycle cohorts (§4). New
   `unexpected-body` issues/new rows trigger the remedy dispatch (§5.1).
7. **Artifacts.** `--timeline-diagnostics` writes JSONL (the workflow uploads it as the
   `timeline-audio-integrity` artifact, `if: always()`, ignoring a missing file).
   `--unexpected-body-evidence` writes a remedy evidence bundle without another provider fetch.

### 2.1 New feeds, before merge

`new-feed-audit.yml` runs `scripts/check_new_feeds.py` on a pull request that adds a file under
`config/cities/` or `config/feeds/` (#3681). It audits the affected cities against the live
listing with no stored records, files no issue and writes nothing. It fails on `stale` or `drift`
for a new feed, and on `unexpected-body` for a source that only new feeds use. An unreachable
provider is a warning. With #3741 it also resolves and probes five recordings per new feed, spread
from oldest to newest (`unfetchable-media`, a check only this script has): two missing, or all it
could tell about, fail; one missing or a refused probe warns. It runs the pull request's code, so it gets no secrets, including the Worker
proxies the daily audit uses. It is not a required check: the maintainer can merge past it.

A new feed added to an existing source is not checked for `unexpected-body`: without records, every
previously seen label on that source would look new.

---

## 3. Check inventory

### 3.1 Feed, archive, and provider checks

- **`unreachable` (error).** The provider fetch raised `ProviderError` (message redacted). The
  checks that need the listing are skipped this run, and the reconciler keeps their existing rows
  and confirm-gate timers (#3394). Agenda, roster, embedded-chapter and timeline checks read
  stored records, so they still run and their rows update or close (#3405). For stale-lifecycle
  incidents this is inconclusive, not recovery.
- **`drift` (error).** `check_empty` found zero episodes after archive-diff triage, e.g. the source
  is empty or the parser broke. Archive-diff triage suppresses a finding when the archive already
  has materialized episodes (provider window shifted) or enough archived history
  (backlog/windowing).
- **`empty` (warn, report-only).** Fewer than `min_meetings_per_body` (default 3) but at least one
  episode, and the archive does not meet the bar. `empty` is in `_NON_ISSUE_CHECKS`: it is printed
  with the run's findings but never opens/refreshes an issue; legacy open `empty` issues close.
  Operator-stamped legacy `audit.lifecycle.status` of `inactive` or `superseded` suppresses
  `empty`/`stale` findings for verified retired feeds.
- **`stale` (warn).** Newest episode older than 5× the feed's median inter-meeting gap, with at
  least 4 samples and a 45-day floor. A feed with a long gap in the last three years also waits
  1.25× that gap, up to 180 days. `archive_newest` corrects for a provider window that dropped
  a recent archived episode. Suppressed by lifecycle states that do not check staleness (`dormant`,
  `retired`, `paused` before `recheck_after`; `paused` resumes staleness checks on/after the date).
  A stale-feed hint may append a likely replacement provider label (from `stale_hints.py`, no
  extra network). Stale findings reconcile as lifecycle incident children (§4.2), not grouped rows.
- **`dormant-resumed` (warn).** A feed with committed `dormant` lifecycle published within the last
  30 days, asking whether regular monitoring should resume. Reconciles as a lifecycle incident
  child.
- **`view-cap` (warn).** Any provider view count reached the 100-item cap. Findings are aggregated
  to one finding per provider, naming every affected city/feed, because the cap says the provider
  window may be truncated until the feed moves to a full-history source.
- **`unexpected-body` (warn).** Provider returned body/title labels not covered by any configured
  body selector or exact one-off `source.body_includes` entry. With #3465, a
  blocking decision in `config/remedy_dispositions.yml` also drops recordings published on or
  before its `decided_at`. A label already in the archive is
  normally ignored to avoid re-filing known historical labels; a configured one-off label with a
  new GUID is reported, and a stale-feed hint can resurface an otherwise-archived label. This check
  feeds automated remediation (§5.1).
- **`rehost-backlog` (warn).** An HLS feed has episodes but none hosted, while the pipeline encoded
  something in at least 3 of the last 5 runs (`run_history.jsonl`). Suppressed when any episode is
  hosted or there is not enough run history to distinguish a new city from a stalled feed.
- **`provider-errors:<provider>` (warn).** Provider had source-fetch failures in at least 2 of the
  last 5 `run_history.jsonl` rows (`provider_errors` map). Emitted against pseudo-slug `(all)` so
  each provider gets a stable consolidated issue.

### 3.2 Audio availability and enclosure checks

- **`dead-audio` (error).** Project-wide finding on `(all)` when episodes with `MEDIA_DEAD` reach
  `dead_audio_alert_threshold` (default 10; configurable in defaults). Counted per unique source
  from persisted records, so archived episodes count; deferred episodes are mentioned for context.
- **`deferred-audio` (warn).** A publisher error on a meeting over two years old is settled, not
  backlog, once tried three times (#3698, `records.audio_failure_settled`). With #3498 the message also says how many open failures have not been tried
  for more than 45 days (`records.audio_retry_stalled`). No backoff is longer than 30 days, so a
  non-zero count means the audio job is not reaching them: treat it as a bug. Even one files the
  issue, below the other thresholds and with settled failures included (decided 2026-12-25). Project-wide finding on `(all)` when episodes in materialization
  backoff (`MEDIA_DEFERRED` plus transient `truncated` / `rate_limited` / `timeout`) reach 5, or
  any deferred episode has reached 8 attempts without recovering. Episodes at 16 or more attempts
  are left out, retried monthly, and printed as `deferred-audio-settled` (no issue). With
  #3466 the limit is 8 for every code except `rate_limited`, `timeout` and `truncated`. Ordinary below-threshold transient
  backoff stays silent.
  With #3752 a recording counts toward the total, the error codes, the examples and the detail table
  only from its third failed try (decided 2026-12-28); the 8-try and not-retried warnings are
  unchanged.
  With #3488 `deferred-audio` and `dead-audio` count each recording once across sources, and the
  issue links example recordings per error code. With #3489 a failure stored under an older
  `AUDIO_HANDLING_REVISION` is retried once without waiting for its backoff.
- **`media-too-large` (error).** One finding per episode rejected before ffmpeg by the
  `source_media_max_bytes` guard (error code `MediaSourceTooLargeError`). Record-only, so archived
  rejections remain visible; scans are deduplicated per source key.
- **`publisher-refused` (warn).** One finding per record store with 10 or more never-hosted
  recordings the publisher refused (`rate_limited`, `source-http-401/403`) at least three times,
  settled ones included. It catches a host that blocks the runners: old recordings settle out of
  `deferred-audio` after three tries, so nothing else would name them.
- **`dead-enclosure` (error).** *With #3470 this is replaced:* `audit.yml` probes 200 served
  links a day (`citypods/enclosure_rotation.py`): known failures, publisher links about weekly,
  then hosted files. A link is reported after failing on two runs; 403/429 are inconclusive; state
  is `feed-health/enclosure_probes.json` in the bucket; a run that did not probe leaves the issue
  alone. `--enclosures` adds each feed's newest three. The behavior before #3470: only runs with `--enclosures` (manual dispatch input). HEAD-probes
  up to 3 newest hosted enclosures per feed; withheld media is skipped. A transient failure
  (network/exception, 429, or 5xx) is re-probed once; a dead probe may attempt the provider's
  `resolve_media_url` and is suppressed if the fresh URL is healthy. Remaining dead URLs are filed
  with the redacted probe detail. Subject to the confirm-before-open gate.

### 3.3 Timeline, audio integrity, and chapter checks

Timeline checks run on episodes with a non-identity timeline (one whose digest over its sources is
non-empty), using persisted records even when no live audio probe is available.

- **Structural EDL checks (error):**
  - `timeline-empty` — non-identity timeline has zero segments.
  - `timeline-overlap` — a segment starts before the previous segment end by more than 0.1 s.
  - `timeline-gap` — an internal gap between consecutive segments exceeds 0.1 s.
  - `timeline-gap-start` — first segment starts after 0.1 s instead of 0.
  - `timeline-source-underrun` / `timeline-source-overrun` — a source segment's `source_start` is
    below 0 or `source_end` exceeds `SourceMedia.duration` by more than 0.1 s.
  - `timeline-chapter-out-of-range` (warn) — served-basis chapters fall outside
    `[0, audio_duration_served]` beyond tolerance, or their `served:<plan-signature>@<edl-digest>`
    stamp no longer matches the current plan. Withheld media is skipped; guidance distinguishes a
    write-once generated served-only set (re-plan + rematerialize) from a stale projection with
    retained source-time originals (recompute from originals).
- **Stored-duration checks (error), when no live stream clock is available:**
  `timeline-duration-mismatch` (segment total vs `audio_duration_served`, tolerance
  max(0.1 s, `timeline_finding_min_delta`), default 1.0 s) and `timeline-short-coverage` (last
  segment end vs `audio_duration_served`, same threshold). Suppressed for withheld or
  confirmed-partial media.
- **Live-probe checks (manual diagnostic/repair dispatch only):**
  - `rendered-duration-mismatch` (error) — first audio stream sample-clock duration differs from
    the EDL duration by >0.5 s and ≥ `timeline_finding_min_delta`; withheld and confirmed-partial
    media are terminal/no-finding, and container-only drift is a non-finding diagnostic.
  - `timeline-source-duration-mismatch` (error) — the stream mismatch is accompanied by a
    source-span duration delta beyond 0.1 s.
  - `timeline-audio-probe-divergence` (error) — the cheap header-only MP4 probe and the
    full-download probe disagree beyond 0.02 s, flagging a broken moov-only assumption.
  - Diagnostic rows also record timeline/stream/container durations, deltas, source telemetry,
    timeline digest, probe errors, availability state, and repair selection. Inconclusive probes
    emit no issue finding.
- **`cross-source-audio-divergence` (error in dry run, warn when repair persistence is enabled).**
  Runs across source-key stores sharing a `city_entity`. For a uid present in multiple stores, it
  compares audio-owned fields, integrity, and planning fields (`chapters`, `chapters_basis`,
  `timeline`, etc.); distinct upstream media groups are compared separately, and aggregate-feed
  suppressed rows are ignored. Canonical copy prefers the unique live-probe `ok` source, else the
  newest `encode_time`; unresolved ties still report but do not mutate. With
  `--persist-timeline-integrity`, differing copies are converged to the canonical copy.
- **`embedded-chapter-sync` (error).** For chaptered MP3 artifacts, `audit_episode_sync` verifies
  the ID3 `CTOC`/`CHAP`/`APIC` frames, `<podcast:chapters>` JSON sidecar, notes TOC, and stored plan
  agree.
- **Repair flags.** Timeline/audio findings can stamp `timeline-replan`, `audio-rematerialize`, and
  `transcript-regenerate` into `integrity.timeline_audio` when `--persist-timeline-integrity` is
  used (requires `--timeline-diagnostics`, `--timeline-repair-min-delta`, and
  `--timeline-repair-cohort`; workflow restricts this to `main`). A later audit clears the flags
  once the probed duration matches. `TimelineStage`, `AudioStage`, and ASR/provider-align recipes
  consume the flags. The scheduled daily run does not pass `--persist-timeline-integrity`; stamping
  is a manual workflow dispatch. Probe self-heal also refreshes stale `audio_duration_served` /
  `served_duration_seconds` during a mutating run.

### 3.4 Extraction-quality checks

- **`agenda-quality` (warn, record-only).** Reads stored agenda quality assessments from
  `agenda_text.quality`; does no fetch or OCR. A finding fires when one episode has at least 3
  rejected assessment attempts, or a feed has at least 3 affected episodes, or at least 20% of at
  least 5 assessed episodes remain rejected, within the 90-day assessment window. Unpublished
  agendas are ignored; terminal rejections and rejections for meetings older than 730 days are
  counted as assessed but excluded from the actionable set (with an "Excluded" note in the finding).
  New issues get `needs:human-verification`; body guidance names affected document URLs and the
  rendered remedy. A changed document hash or agenda-quality pipeline version bump reopens an
  excluded assessment.
- **`agenda-quality-settled` (warn, report-only).** Names the terminal agenda rejections
  (`ambiguous-native-and-ocr` / `corrupted-native-text` on unchanged bytes) excluded above, by
  reason, uid, date, and source. It has no recency cutoff and is in `_NON_ISSUE_CHECKS`, so it is
  reported but never filed.
- **`roster-quality` (warn, record-only).** Reads `minutes_roster` statuses from records; statuses
  stamped with an older `MINUTES_ROSTER_PARSER_VERSION` or `unverified` are left to the parser
  backfill, and `empty` statuses are considered only within 90 days. Only `disjoint` rosters
  (parsed names share nobody with the same body's prior roster baseline) are reported on sight;
  empty/unusable rosters fire only in aggregate when at least 3 of the considered rosters are
  empty and they are at least 50% of assessed rosters. Baselines require at least 3 members,
  look back 730 days, compare within the same body (combined feeds compare per body), skip joint
  meetings, and quarantine suspect rosters until a later roster corroborates turnover. Guidance
  includes affected uids and resolution steps.
- **`roster-mismatch` (warn, #3735).** A member the feed body's recent roll calls mark present is
  not among the current members its `membership_sources` list. A name counts when present in 2 of
  the newest 8 meetings, one of them among the newest 2, with at least 4 meetings in the last 180
  days; a roster naming nobody listed is ignored. Skipped when any source for the city returns no
  rows. Listed members named in no roll call are shown in the message but never file on their own. With #3782 a
  member is not missing if their source shows them gone and they attend no more than 14 days after
  that (the handover): a term that has ended, or a name a page has since dropped. A departure
  applies only to the body left. `query_members` applies the same rule before adding attendees.
  With #3795 minutes older than the list's newest current term are excused the same way, and a member
  a Granicus board page still lists past their term runs through the day it was read.
- **`embedded-chapter-sync`** is covered in §3.3 because it is also an artifact-consistency check.

### 3.5 City meetings-page checks

- **`meetings-url-dead` (error)** and **`meetings-url-changed` (warn).** Per-slug checks (§4.1),
  run only with `--meetings-urls` (always set by `audit.yml`). One probe per unique city meetings
  URL is attributed to the shortest city slug to avoid dozens of duplicate issues per
  multi-board city. 404/410/451 is dead; a redirect from a configured path depth ≥3 to a final
  depth ≤1 (with a changed URL) is "changed"; 403/429, other statuses, and probe exceptions are
  inconclusive. These issues carry `needs:human-verification` and intentionally do not auto-close
  while that label is present; the footer tells the maintainer to verify/update the city YAML
  and remove the label.

---

## 4. Reconciliation to GitHub

### 4.1 Consolidated and per-slug issues

- **Grouping.** Every check except `meetings-url-dead`, `meetings-url-changed`, `stale`, and
  `dormant-resumed` uses one consolidated issue per check (`key=check`). The per-slug checks use one
  issue per `(slug, check)` (`key=slug::check`). `empty` and `agenda-quality-settled` are
  report-only (`_NON_ISSUE_CHECKS`).
- **Matching and title.** Open issues are discovered by `signal:feed-health` label and matched by
  the hidden `<!-- citypods:feed-health:key=... -->` marker in the body, never by title. The
  consolidated title is `[feed-health] <check>: N feed(s)`, adding
  `across M city(ies)` when the city count differs from the feed count, so it can refresh every
  run without breaking matching.
- **Body structure.** Consolidated bodies contain a hidden marker, key marker, severity, current
  summary, check-specific guidance, an `### Affected feeds` table (`Feed | City | Since | Severity |
  Count | Example`), an optional capped `### Documents` section with per-uid agenda/minutes URLs,
  the common footer, and a hidden JSON state block (`check`, `first_seen`, and per-slug
  severity/count/example/documents). With #3740 a finding may carry Markdown `detail`, rendered in
  a `### Detail` section (6,000 characters) and kept in the state row; `deferred-audio` uses it for
  open failures by code and source, with tries so far, tries to settle and the next retry, and its
  warnings (8+ tries, not retried in 45 days) lead the message. The state block is the persistent `first_seen` ledger; there is
  no external state file for per-feed history. Bodies are kept under GitHub's limit with caps:
  60 rows, 8,000 document characters, 60,000 body characters, 180-character examples (500 for
  `agenda-quality` and `roster-quality`). The renderer progressively sheds state detail, examples,
  rows, and document links until the body fits.
- **Comments and edits.** Body edits happen when state/detail or title changes. A visible activity
  comment posts only when the affected-feed set changes (a feed newly fails or clears), not on
  cosmetic day-count refreshes or changed detail on an existing row. This keeps the tracker quiet.
- **Labels.** New consolidated issues get `signal:feed-health`, `type:operations`, and the current
  severity label (`severity:error` or `severity:warn`); new `agenda-quality` issues also get
  `needs:human-verification`. Existing issues have their severity label swapped as needed (and
  `agenda-quality` keeps the human-verification label). Per-slug and lifecycle-child issues always
  get `needs:human-verification`. Labels are ensured by the script before reconciliation.
- **Per-slug updates.** A changed body edits the issue and posts an activity comment. Closing a
  per-slug issue is skipped while `needs:human-verification` is present (except obsolete dead-URL
  issues whose recorded status is no longer a dead status); once verified, the human removes the
  label so a later clean run can close it.

### 4.2 Lifecycle incident batches (`stale` / `dormant-resumed`)

The four lifecycle states are committed in feed YAML (`active`, `paused`, `dormant`, `retired`) with
mandatory reasons for non-active states, and optional evidence URL validated through the SSRF gate.
See [`review/37`](37-stale-feed-lifecycle-and-provider-migration.md) for the locked model and
provider-migration identity contract.

- **One issue per batch.** Stale and dormant-resumed findings use neither consolidated rows nor one
  issue per feed. A batch issue (`<!-- citypods:stale-batch:v2 -->`, title
  `[feed-health] stale feeds YYYY-MM-DD: X open / Y total`) has one checklist line per feed with its
  evidence and provider/config links. A new one is opened only when no open batch has room; the cap
  is 40 feeds, which keeps the body under GitHub's size limit (`citypods/stale_batch.py`). State is
  one hidden JSON block, read by both the audit and `/stale`. Generated text sits between
  `<!-- citypods:generated:start -->` / `<!-- citypods:generated:end -->`; maintainer notes outside
  them are preserved. Updates edit the body without a comment; closing comments.
- **Recurrence and closure.** A line is ticked when a later conclusive audit sees the finding gone
  (a provider-unreachable or hard-empty active audit is inconclusive and keeps it open), or when a
  committed lifecycle disposition suppresses the check. A new finding after that is a new line that
  names the earlier issues. The issue closes when every line is ticked. While the legacy GH#774
  marker-owned `stale` issue is open, all `stale` reconciliation is suppressed.
- **Replaced layout (2026-12-22).** The first design used a cohort parent with one native sub-issue
  per feed, so one upstream change filed many issues at once (GH#3418 and 17 children). The audit
  folds any open child into a batch, keeping its `first_seen`, then closes the child and its parent.
  `scripts/migrate_stale_issue.py`, the finished one-time GH#774 conversion, was removed.
- **Lifecycle commands.** Maintainers with repository write/maintain/admin permission comment on
  the batch issue, naming one or more feeds (space or comma separated) or `all`:
  `/stale pause <feeds> --until YYYY-MM-DD --reason "..." [--evidence URL]`,
  `/stale dormant <feeds> --reason "..." [--evidence URL]`,
  `/stale retire <feeds> --reason "..." [--evidence URL]`, or
  `/stale activate <feeds> --reason "..."` for dormant-resumed lines. `all` means every open stale
  line (for `activate`, every open dormant-resumed line). One command makes one PR covering all the
  named feeds, on branch `chore/stale-<issue>-lifecycle-<hash of action and feeds>`, so a second
  command for other feeds does not overwrite the first. The command runner
  parses strictly, resolves each feed YAML from the issue's recorded lines, recreates the edit from fresh
  `main`, validates the full catalog plus focused tests, and opens or updates one deterministic
  review PR (`chore/stale-<issue>-lifecycle`). It never pushes to `main`; merging the PR is the
  human approval, and a later audit observes the committed state and closes the child. Equivalent
  reruns reuse the same PR.
- **Config state semantics.** `active` polls and checks staleness; `paused` polls and skips
  staleness until `recheck_after`, then checks again; `dormant` polls but skips staleness and emits
  `dormant-resumed` on recent publication; `retired` does not poll/report findings and renders
  archived records only, never deleting records or artifacts. Legacy `audit.lifecycle.status` of
  `inactive`/`superseded` is a compatibility suppression for old configs.

### 4.3 Confirm-before-open gate

`citypods/audit_confirm.py` holds **new** issues for transient-prone checks:
`dead-enclosure`, `drift`, `view-cap`, `media-too-large`, `roster-quality`, `roster-mismatch`,
`meetings-url-dead`, and, with #3795, `membership-source-empty`.
With #3470 `dead-enclosure` leaves this list: the rotation confirms each link itself.

- Enabled by `--confirm-findings`. State is `feed-health/pending_confirmations.json` in the bucket.
- A gated finding passes when the same `(check, feed)` was also bad on an earlier run at least
  `MIN_AGE_HOURS` (12) ago, or when that check already has an open issue (existing issues keep
  updating; no row is held/closed by the gate).
- State is a JSON map `"<check>|<slug>" -> first_bad_iso`; cleared findings are forgotten, skipped
  checks (e.g. `dead-enclosure` when `--enclosures` was not passed) and out-of-scope feeds carry
  their entries forward, and unparseable timestamps reset to now. A missing/corrupt object fails
  quiet (at worst one run's delay); an unreadable bucket is not saved over. Held findings are printed as `HOLD` lines.

### 4.4 Closing and scoping rules

- A consolidated check with zero affected feeds closes its open issue with
  `✅ Resolved — no feed currently fails this check.` only when `close_allowed` is true;
  otherwise it prints `SKIP-CLOSE` and leaves the issue open. Stale/lifecycle children apply the
  same `close_allowed` guard plus their inconclusive-audit guard. Per-slug checks close with
  `✅ Resolved — the feed-health check now passes.` once the label is removed (or the dead-URL
  issue is obsolete).
- `--city` restricts both findings and allowed issue mutations to that city's feeds. With #3465
  neither it nor `--issue` files or rewrites the catalog-wide `deferred-audio` / `dead-audio` rows. Prior rows and
  `first_seen` values for out-of-scope feeds are carried forward unchanged so a scoped run never
  appears to clear them; out-of-scope issues are not edited or closed.
- `--dry-run` reads open issues and state to print `CREATE`/`UPDATE`/`CLOSE`/`SKIP-CLOSE` actions
  without mutating GitHub. `--issue` scopes the audit to sources named in that issue's embedded
  state (falling back to body-selector sources for unexpected-body evidence when state cannot be
  resolved); `--unexpected-body-evidence` alone scopes to sources with a body filter or exact
  inclusion.

---

## 5. Remediation and repair integrations

### 5.1 Unexpected-body remedy

`remedy-unexpected-bodies.yml` is `workflow_dispatch`-only (it requires `main`), deliberately not an
`issues: opened` listener, to avoid an attacker-controlled trigger surface. `audit.yml` holds
scoped `actions: write` and dispatches it best-effort when reconciliation *creates* a new
consolidated `unexpected-body` issue or adds newly affected feed rows to an existing one; cosmetic
refreshes do not re-dispatch. A dispatch failure only warns; the issue remains correctly filed.

The workflow re-fetches evidence through
`scripts/audit_feeds.py --dry-run --unexpected-body-evidence` (same detection rules, no separate
fetch), classifies findings in bounded batches with an LLM (model proposes only; schema/size/
reference checks reject bad proposals), and, with `apply=true`, applies accepted additions through
`citypods/feed_yaml_edit.py` (line insertion preserving comments; re-parse and diff check),
re-runs the audit's own matcher on the evidence against the edited config
(`unmatched_after_apply`) to confirm accepted labels no longer show as unexpected (reverting on a
broken claim), records routing regressions, runs config load, Ruff lint/format, and the full
pytest suite within a 540 s budget, and opens a PR containing accepted/rejected reports without a
closing keyword. A merged PR does not close the feed-health issue; a later audit must observe
zero unmatched rows. If rows appear later, maintainers comment `/remedy` on the issue to
re-dispatch. `/remedy` checks live repository write permission, requires the
`<!-- citypods:feed-health:key=unexpected-body -->` marker on the issue, and runs from
`commands.yml`. Full policy and evidence boundaries live in
[`review/51`](51-unexpected-body-remedy-flow.md).

### 5.2 Commands summary

- `/stale ...` (on stale/dormant-resumed children) → lifecycle YAML PR created/updated by
  `scripts/stale_commands.py`; see §4.2.
- `/remedy` (on an unexpected-body consolidated issue) → re-dispatch
  `remedy-unexpected-bodies.yml`; see §5.1. Other remedy commands (`/remedy reopen <decision_id>`
  etc.) are owned by the remedy design in `review/51`.

---

## 6. Workflows and scheduling

- **`audit.yml`**: daily cron `32 12 * * *` (UTC) plus `workflow_dispatch` inputs `enclosures`,
  `timeline_repair`, `timeline_repair_min_delta` (default `"1.0"`), `timeline_repair_cohort`,
  `timeline_diagnostics`, `timeline_finding_min_delta` (default `"1.0"`). Permissions are
  `contents: read`, `issues: write`, and narrowly scoped `actions: write` for remedy dispatch.
  Concurrency group `feed-audit`, cancel in progress. The run always passes `--meetings-urls
  --confirm-findings --timeline-finding-min-delta`; `--enclosures` is added only on
  manual `enclosures=true`; `timeline_repair=true` requires `main` and a non-empty cohort label and
  adds `--persist-timeline-integrity` plus the repair flags; `--timeline-diagnostics` is added for
  either diagnostic request or repair. With #3470 every run also passes `--enclosure-budget 200`. The diagnostic artifact is uploaded as
  `timeline-audio-integrity`.
- **`prune-state-cache.yml`** (#3783): every six hours, deletes all but the newest `build-state`
  cache on `main`, so it does not push other workflows' caches out. With #3837 it also keeps only
  the newest CodeQL overlay database per language.
- **`availability-report.yml`** (manual, read-only): per city, year and body counts of available,
  unavailable, no-video, cancelled and pending meetings, plus a CSV dating each unavailable, no-video and cancelled one
  (`citypods/availability_report.py`). No-video needs a calendar source, and is matched to a
  recording by date and the distinctive words of the board name, so treat it as an estimate.
- **`commands.yml`**: `issue_comment`-driven jobs validate `/stale` lifecycle commands and `/remedy`
  (both re-check live repository permission, not just comment association), and handle remedy
  feedback commands.
- **`remedy-unexpected-bodies.yml`**: manual/audit-dispatched remediation worker; requires `main`
  and uses its own tightly scoped write permissions only on the apply path.

---

## 7. Underlying producers and persisted fields the audit inspects

Changes here can change feed-health outcomes even when `citypods/audit.py` is untouched. Record
them in the update log.

- **Provider adapters and fetch path** — produce fetched episodes, body labels/one-offs, provider
  error codes, `provider_errors` in `run_history.jsonl`, and `meetings_url` probe behavior. Affects
  `unreachable`, `provider-errors:*`, `unexpected-body`, `empty`/`drift`, `view-cap`, and
  `meetings-url-*`.
- **Record store and archive** — append-only `sources/<source_key>/episodes.json`, stable UIDs,
  `merge_persisted`, `source_id`/provider migration, and `run_history.jsonl`. Affects every
  record-based check, archive-diff suppression, and `close_allowed`.
- **Audio materialization and availability** — `audio.error` / `attempts` / hosted URL,
  `media_availability` (`withheld`, `confirmed_partial`), `source_media_max_bytes`, transient codes
  (`truncated`, `rate_limited`, `timeout`), enclosure resolution. Affects `dead-audio`,
  `deferred-audio`, `media-too-large`, `dead-enclosure`, `rehost-backlog`, and timeline/audio check
  suppression rules.
- **Timeline, audio, transcript, and chapter stages** — EDL/segment structure, `timeline.version`
  and digest, source `duration`/`duration_basis`, served-duration fields
  (`audio_duration_served`, top-level `served_duration_seconds`), repair flag consumption
  (`timeline-replan`, `audio-rematerialize`, `transcript-regenerate`), chapter basis stamps
  (`served:<plan-signature>@<edl-digest>`), `RemapStage`/`ChaptersStage` behavior, and embedded MP3
  ID3/JSON/TOC packaging. Affects all `timeline-*`, `rendered-duration-mismatch`,
  `timeline-audio-probe-divergence`, `cross-source-audio-divergence`, and `embedded-chapter-sync`.
- **Agenda/OCR/minutes extraction** — agenda quality assessment schema and attempts, terminal
  assessment rules and pipeline version `AGENDA_TEXT_QUALITY_VERSION`, OCR/native extraction
  outcomes, roster parser statuses and `MINUTES_ROSTER_PARSER_VERSION`, and published minutes
  timestamps. Affects `agenda-quality`, `agenda-quality-settled`, and `roster-quality`.
- **Storage and state plumbing** — canonical state pull/restore, R2/B2 routing, storage range-read
  probes for the header-only audio check, the `feed-health/pending_confirmations.json` object, and the timeline
  diagnostics artifact. Affects `close_allowed`, probe results, and confirm-gate behavior.

---

## Triage findings

What recurring tickets traced back to, so the next pass can start from here. Newest first.

A Paseo schedule, `citypods-feed-health`, runs a pass daily at 06:00 America/Chicago; its workspace
title is `MM-DD Feed health`. Each pass records what it did and what should follow here, including
passes with nothing to do, in a `docs/` pull request that it merges itself once CI is green.

### Open follow-ons

Check these at the start of each triage pass. When one is done, delete its row and record the result
in that day's entry below.

| Added | Follow-on | How to check | Done when |
|---|---|---|---|
| 2026-12-31 | The remaining San Antonio streams get hosted (#3886) | 488 hosted since 2026-12-31 (79 more since 2027-01-01); 11 unhosted no-error (all `confirmed_empty`), 3 `rate_limited` at 2 tries (`769e0639bd90772b`, `df23ee66eff561d2`, `ead5ffbe6f00ccd9`), 4 settled `rate_limited` at 3 tries, 3 `timeline-cache` rev 4 (1 try), 2 `missing` (`31620592d553762b`, `97b024fc1e4e4fe6`, rev 12) | The unhosted streamable count reaches 0 |
| 2026-12-31 | Watch the relay's CPU time against the free plan's 10 ms | Post-#3906/#3911 (`2027-01-01T20:00–23:59Z`): **9** `exceededResources` at `23:00Z`, 4 `scriptThrewException`, p50=8.0–9.7 ms, p99=17.2–18.4 ms. #3932 halves batch size on cutoff | A week of runs with zero `exceededResources` |
| 2027-01-01 | Short non-Granicus direct-copy header check (#3910) | Merged `17:20:56Z`, 27 min after Travis County `90b6c938ddec5858`'s last try (`16:53:35Z`, attempts=10, rev 12); next retry ~2027-01-31 unless reset/bumped | Classified `silent` instead of `timeline-cache` |
| 2027-01-01 | Stream relay batch cap and `74520d94` (#3911) | Endpoint labels verified live in `53196996554` (`chunklist`, `segments?from=1650&count=15`, `segments?from=5430&count=15`); check `74520d94` hosts after prefetch/cap deploy | `74520d94` hosts with 0 `stream relay sent too much` |
| 2027-01-02 | Held Pflugerville P&Z `roster-mismatch` (#3930) | Check next daily audit after #3930 merges | `pflugerville-tx-planning-and-zoning-commission` is no longer held/filed |
| 2027-01-02 | Aux-provider document allowlist rejections (#3931) | Check Audio runs after #3931 merges for absence of `pflugerville.legistar.com` and `wacotexas.primegov.com` allowlist errors | 0 `not in the allowlist` errors in `minutes_text` / `agenda_text` |
| 2027-01-02 | Halve stream relay batch on cutoff (#3932) | Check Audio runs after #3932 merges when a batch cuts off | Logs show smaller `segments?from=...&count=` retries and fewer failed streams |

**Decided 2026-12-29: no report goes to Austin** about its 37 broken 2008–09 video pages (ids
45360–45396 on `austintx.new.swagit.com`). Instead #3817 adds an on-demand record of what is
missing anywhere (§6, `availability-report.yml`).

### 2027-01-02 (no open ticket; audit run 53193302810, Audio runs 53196996554/53249789873, full 43-store survey)

No `signal:feed-health` issue was open: #3889 auto-closed on audit run `53193302810`
(`2027-01-01T20:49:17Z`). That audit held one finding:
`pflugerville-tx-planning-and-zoning-commission [roster-mismatch]` (Robert Romig). Deep inspection
of the audit log, recent Audio logs, Cloudflare Worker analytics, Pflugerville's membership ledger,
and all 43 B2 record stores uncovered three root-cause bugs. Three PRs were opened (#3930, #3931,
#3932), each reviewed with CodeRabbit CLI and updated for every valid finding.

| Found by | Root cause | Outcome |
|---|---|---|
| Audit run `53193302810`: held `roster-mismatch` on `pflugerville-tx-planning-and-zoning-commission` (Robert Romig) | Romig's Legistar term ended `2026-12-31`, which `#3782` should excuse. `check_roster_mismatch` put `minutes`-only claims into `departed_by_body`, creating `{}` for `Planning & Zoning Worksession`. Because `{}` is not `None`, his `2026-01-05` worksession attendance popped `departed["romig"]` for the whole commission | #3930 (open): export `ROSTER_SOURCE_KINDS` from `citypods/membership.py` and filter `history` to roster-source claims only |
| Audio runs `53249789873` & `53196996554`: 508 `pflugerville.legistar.com` and 46+1 `wacotexas.primegov.com` allowlist rejections in `minutes_text` | `_document_allowed_hosts(city)` in `citypods/stages.py` only checked `city.provider`, ignoring `city.aux_provider` / `city.aux_source` (also affecting `dallas-tx` and `san-antonio-tx`) | #3931 (open): merge `allowed_hosts_for_city(city.aux_provider, ...)` and exact configured `aux_source` hostnames for providers without a static allowlist (`onemeeting`, `civicengage`), without widening constrained primaries to `None` |
| Audio run `53196996554` + CF analytics (`2027-01-01T20:00–23:59Z`): `ead5ffbe6f00ccd9` and `df23ee66eff561d2` died with `stream relay response was cut off (segments?from=1650/5430&count=15)`; 9 `exceededResources` at `23:00Z` | When the Worker hits the 10 ms CPU cap mid-batch, `download_stream` retried the exact same `count=15` three times instead of halving | #3932 (open): halve `batch_size` immediately down to 1 on short-body cutoff or `ChunkedEncodingError`; keep 3 retries for single-segment cutoffs |

**Closed 2027-01-01 follow-on (production proof):**

- **Relay-only player stream reads (#3909):** Audio run `53196996554` had **0** non-preflight direct
  reads of `archive-stream.granicus.com` (only `media preflight unknown` log lines).
- **Endpoint labels (#3911):** Run `53196996554` logged `stream relay answered 404 (chunklist)`
  (`769e0639bd90772b`) and `stream relay response was cut off (segments?from=1650&count=15)` /
  `(segments?from=5430&count=15)`.

**Full 43-store survey (2027-01-02 12:06 UTC):** 0 stalled failures (>45 days), 0 `source-changed`,
0 `publisher-refused` stores (San Antonio is down to 6 refused, threshold 10), and 0 active
non-missing/non-`confirmed_empty`/non-suppressed backlog at 3+ tries. San Antonio has **488**
recordings hosted since 2026-12-31; the 11 unhosted no-error rows are all `confirmed_empty`.
`deferred-audio-settled` is 46 unique records (Austin 37 `source-http-500`, San Antonio 4
`rate_limited`, Fort Worth 2 `timeline-cache`, Denton 2 `timeline-cache`, Travis County 1
`timeline-cache`). `90b6c938ddec5858` (Travis County) last ran at `2027-01-01T16:53:35Z` (27 min
before #3910 merged at `17:20:56Z`), still `timeline-cache` at rev 12 / 10 tries. Waco
`4806f50c87b7820c` already has hosted audio (`2026-10-28`); it only hit the `wacotexas.primegov.com`
allowlist bug in `minutes_text`. Two previously `missing` San Antonio rows (`31620592d553762b`,
`97b024fc1e4e4fe6`) retried under #3904 at `2027-01-01T17:10–17:26Z` and hit `rate_limited` rev 12.

**Relay CPU time measured (Cloudflare GraphQL, post-#3906/#3911):**

- `2027-01-01T20:00Z`: p50=9.71 ms, p99=17.17 ms (`success=1402`)
- `2027-01-01T21:00Z`: p50=9.16 ms, p99=18.44 ms (`success=5087`)
- `2027-01-01T22:00Z`: p50=9.25 ms, p99=18.27 ms (`success=6591`, `scriptThrewException=3`)
- `2027-01-01T23:00Z`: p50=8.04 ms, p99=17.42 ms (`success=4876`, `scriptThrewException=1`,
  **`exceededResources=9`**)

**Policy questions / suggested follow-ons (not applied without maintainer confirmation):**

- Lower `_BATCH_SEGMENTS` from `15` to `8` (or `10`) to push p99 CPU time comfortably under the
  10 ms free-plan limit, at the cost of +50–88% more Worker requests per recording against the shared
  100k/day quota.
- Whether to bump `AUDIO_HANDLING_REVISION` (currently `12`) or run a targeted backoff reset for
  Travis County `90b6c938ddec5858` so #3910 executes now rather than waiting until ~2027-01-31.
- Whether to reset `minutes_text` backoff on Pflugerville/Waco records after #3931 merges (otherwise
  they recover gradually as backoff expires).
- Still open from 2026-12-31: report-only jump alert for first-time failures; Dependabot alerts
  (28 open on `main`, 15 high — outside feed health).

### 2027-01-01 (#3889, stream relay run 53114766753, full 43-store survey)

Only one feed-health issue was open: #3889 (`deferred-audio`: Fort Worth `c9431d49f1b24d5a`
`truncated` at 8 tries, Travis County `90b6c938ddec5858` `timeline-cache` at 7 tries). The last
audit was run 53029973069 (2026-12-31 20:02 UTC). Both items in #3889 are now clear of the active
backlog, so #3889 will auto-close on the next daily audit. Two root-cause PRs were opened (#3910,
#3911), both reviewed with CodeRabbit CLI and updated for every valid finding.

| Found by | Root cause | Outcome |
|---|---|---|
| #3889 Travis County `90b6c938ddec5858` (`669b8cfa91.mp4`, now settled at 9 tries) | Publisher serves a valid 748,960-byte, 2.88s MP4 for a 56,194s declared meeting. `_download_audio` discarded any direct copy under 50% of declared length without checking the remote header for non-Granicus files, so `silence.py` retried forever as `timeline-cache` | #3910 (open): check non-Granicus direct short copies against all remote audio stream headers (`-select_streams a`) with a tight tolerance (`max(2.0, 0.005 * source)`) and call `on_verified_short` only (not `on_verified_whole`) |
| #3889 Fort Worth `c9431d49f1b24d5a` (clip 6470) | Already fixed by #3868/#3880 | Hosted at `2027-01-01T00:57:06Z` (82.3s, `available`) |
| Run 53114766753: `stream relay sent too much` on `sanantonio_74520d94-090c-4f16-b684-30809b6f8a5a.mp4` | 640×480, 5.7 Mbps stream (`media_0.ts` 1.93 MB) exceeds the 2 MiB/segment (30 MiB/batch) client assumption | #3911 (open): 60 MiB batch cap (under 64 MiB session limit) and immediate batch halving down to 1 segment on overflow / `SecurityError` |
| Run 53114766753 + CF analytics (`09:48–10:12 UTC`): 65× `stream relay answered 404` and 21×3=63× `stream relay response was cut off` (`scriptThrewException`, avg 6.0 subreqs) | Burst against 32-hex San Antonio streams that answered 200 directly later (~2h afterward), followed by 23 consecutive 9h `stream relay ok`. Logs did not distinguish `chunklist` vs `segments?from=`, and aborted `pump()` calls never cancelled prefetched `ahead` bodies | #3911 (open): include endpoint label in `StreamRelayError`, cancel remaining `ahead` bodies after immediate `writable.abort`, and pass `ctx.waitUntil(done)` |

**Closed 2026-12-31 follow-ons (production proof):**

- **Runner refusal no longer marks `missing` (#3880):** San Antonio `missing` with `timeline-cache`
  is `0` (was 15). Total `missing` in that store is 6 (1 `none`, 5 `rate_limited` rev 11).
- **Previously `missing` San Antonio recordings recover (#3904):** `0e78caf10aaa464f` is hosted
  (`recovered`, 32,407.2s, `2027-01-01T04:17:23Z`).
- **Existence checks stop spending quota (#3903):** `09:00–11:59 UTC` had 11,315 successful Worker
  requests for 26 hosted 9-hour recordings (~435/rec including retries and probes vs ~333 segment
  batches).
- **Replaced Fort Worth video (#3880):** `c9431d49f1b24d5a` is hosted (`available`, 82.3s).
- **New `missing` meetings rechecked daily (#3881):** Dallas `e2c4d7329299c2d4` is hosted
  (`recovered`, 571.8s, `2026-12-31T20:54:01Z`).

**Full 43-store survey (2027-01-01 12:06 UTC):** 0 stalled failures (>45 days), 0 active
non-suppressed backlog failures at 3+ tries, and 0 `publisher-refused` stores (10+ refused). The 10
Austin `all-boards` `error` records from `2026-12-16` were all verified `aggregate_suppressed: True`
(owned by `austin-tx-city-council`, where they are settled `source-http-500`).

**Relay CPU time measured (Cloudflare GraphQL, last 16h):**

- Before #3906 (30 segs, `01:00–04:00 UTC`): **181** `exceededResources`, p50=12.5–15.4 ms,
  p99=24.2–26.5 ms.
- After #3906 (15 segs, `09:00–11:59 UTC`): **0** `exceededResources`, p50=7.3–7.6 ms,
  p99=11.4–11.8 ms (slightly above the 10 ms free-plan mark at p99, with nothing cut off).

**Policy questions / suggested follow-ons (not applied without maintainer confirmation):**

- Whether to lower the stream relay batch size below 15 (e.g., 10–12 segments) to push p99 CPU time
  under 10 ms, at the cost of +25–50% Worker requests against the shared daily quota.
- Whether to leave `AUDIO_HANDLING_REVISION` unchanged in #3910/#3911 (avoiding a catalog-wide retry
  burst and conflict with open #3909) or bump it once #3909 merges.
- Still open from 2026-12-31: report-only jump alert for first-time failures; Dependabot alerts
  (28 open on `main`, 15 high — outside feed health).

### 2026-12-31 (no open ticket; survey of every record store)

No feed-health issue was open and the last audit (run 52826947569) filed and held nothing. Reading
every record store showed two tickets on the way. #3864 and #3868 merged the same day.

| Found by | Root cause | Outcome |
|---|---|---|
| 130 San Antonio `timeline-cache` failures, all first tries in the past day, mostly 2007-2011 meetings | Absent from the Swagit bucket and `archive-video.granicus.com`, but the video page streams them from `archive-stream.granicus.com`. The pipeline knew two of the three copies, and would have marked them `missing` on the second try | #3864 falls back to the stream |
| Fort Worth `c9431d49f1b24d5a`, `truncated` 7 times | Its cuts were planned from a 362s file; the publisher's file is now 103s, so every encode was empty. It would have filed `deferred-audio` at the 8th try, about 2027-01-06 | #3868 records `source-changed` and replans |

Of 142 failing San Antonio recordings, 140 had a playable stream. Of the recordings already
`missing` elsewhere: the Denton, Fort Worth and Pflugerville ones sampled have none (the stream host
answers 404), so those verdicts stand. Their player pages were checked, not only file addresses.

**Rule for removals:** before a recording counts as removed, try every copy the publisher's own
player uses. Read the player page; a file address that answers 404 or `AccessDenied` is one copy.

The follow-on for the Actions cache passed: 7.95 GB in use on 2026-12-31, and the scheduled prune
runs succeed.

**Decided 2026-12-31.** A new Dallas TIF meeting (`e2c4d7329299c2d4`, 2026-12-18) was marked
`missing` the day it was published, because the video was not ready, and a `missing` verdict was
rechecked only after 30 days. Its download works now. A `missing` or `invalid` meeting under 14 days
old is now rechecked daily (`records.NEW_RECORDING_AGE`); older ones keep 30 days.

**After the merges (Audio run 52989273825).** #3864 and #3868 did not do all they were meant to on
GitHub's runners, which are refused things that answer a laptop:

- `archive-stream.granicus.com` answers a runner 403. One recording hosted (`df74b0a4954d3c15`);
  128 are `rate_limited`, which settles without a ticket on meetings this old.
- Three recordings were still marked `missing` (e.g. `0e78caf10aaa464f`). The resolver's archive
  check did not say `gone`, so it kept the archive address, and a later check of that address did.
  A runner gets a different answer from the archive on different requests.
- The `source-changed` guard did not fire for Fort Worth `c9431d49f1b24d5a`: it asked the file's
  header, which the runner is refused.

#3880 takes the stream unless the archive answers that the file is there, and accepts a
byte-verified Worker copy in place of the header. #3880 and #3881 (the daily recheck) merged the
same day; neither has production proof yet.

**Rule for new fallbacks:** a probe that worked from a laptop is not proof. Confirm it from a runner,
or make a refusal lead to a retry and never to a verdict.

**The stream host refuses non-browser user agents.** A request with `Lavf/…` or curl's default gets
403 from anywhere; with `http.USER_AGENT`, which the pipeline sends, a laptop gets 200. Runners are
refused even with it. Test with the pipeline's user agent.

**Cloudflare can read the streams (tested 2026-12-31).** From a `wrangler dev --remote` preview on
the maintainer's login, three recordings answered 200 for the playlist, chunklist, and first and
last segments. Nothing was deployed. A preview can run at a different Cloudflare location than a
runner's request reaches, so the first relayed recording still needs proof from a runner.

Each recording has one variant (320x240 video with audio, at most 628 kbps, no audio-only) and about
4,800 segments. For about 130 recordings that is up to 340 GB, and about 630,000 requests if the
Worker relays one segment per request. Joining several segments per request would cut the count.

**Decided 2026-12-31: build the relay, batched and paced.** The maintainer's condition: it must not
use up the request allowance the dispatcher Workers share, so it backs off above 90% of the
straight-line pace. The account had used 9,592 requests on 2026-12-30.

**First relayed run (53048655457): nothing hosted.** All 128 recordings got 503. In the window the
Worker took about 378 requests that made no outbound call, which is what a missing
`ANALYTICS_API_TOKEN` or `ACCOUNT_ID` does; a failed usage query makes one call each. CPU time was
about 1 ms, so the 10 ms limit was not the cause and is still untested under a real relay. The 128
are now `rate_limited` at 3 tries, so `publisher-refused` should file for San Antonio at the next
audit: that is expected until the relay works. No further records were marked `missing` (15, as
before).

**The relay works (run 53057109473).** `ACCOUNT_ID` had not been set. With it, and the 128 reset
with `maintenance-resets.yml` (`operation=backoff`, `error=rate_limited`), two nine-hour recordings
hosted, none failed, and 126 were deferred (`deferred_cache_stop`). The run crossed midnight UTC,
where the pacing line restarts at zero, and the Worker's requests passed it, so the stream relay
shut. The dispatcher used under 100.

**Where the requests went (correction).** This entry first said the existing archive relay made
about 3,600 requests. It downloaded one file, about 70 requests; the two hosted recordings needed
about 340. The most likely cost was existence checks: a missing archive file answers 403, the shared
session retried it three times, and each step that used a recording asked again. The retries are
confirmed in the code; the split is an inference, because Cloudflare's analytics show no request
paths. Partial stream downloads dropped by pacing may also have counted. #3903 asks once per file
per run, without retries.

**Decided 2026-12-31: keep the strict straight line** just after midnight UTC. A deferred recording
records no failure and a later run takes it, so the cost is a delay.

**Decided 2026-12-31: recheck `missing` verdicts after an audio-handling change, from revision 7.**
A `missing` meeting kept its 30-day wait even after a fix that could host it. Rechecking every
verdict older than the current handling would have meant about 550 at once, mostly old Granicus
ones; from revision 7 it is about 23, the San Antonio ones among them (#3904).

**Suggested follow-ons, not started** (they need the maintainer's go-ahead):

- A report-only line in the daily audit when first-time failures jump, so a fault like the 130 San
  Antonio ones shows before any ticket.
- Triage the Dependabot alerts on `main` (about 30, 15 high). This is outside feed health.

### 2026-12-30, evening: the absent archive files are recorded as missing

Production proof for the follow-on: all 20 recordings are `missing` in their record stores.

| Recordings | What fixed it | Run that showed it |
|---|---|---|
| 12 San Antonio | #3836: the Worker relays the archive's `AccessDenied` | 52803452321 (`verdict=gone direct=403 worker=403`) |
| 8 Fort Worth | #3852: `DownloadFile.php` redirects to `/fortworthgov/`, which names no file | 52836314597 (`the archive URL names no file`) |

#3852 also stops the Worker's own 404 (a tenant it does not relay) reading as `gone`.

Two other Fort Worth recordings (`3cedc58365d9409b`, `7a83c20463e77098`) still read `rate_limited`.
Their files download through the Worker but have no `moov` atom, so they are damaged, not missing
or throttled. The code is misleading; they are old enough to be settled, so no ticket depends on it.

Check `media_availability.state` on a record for the verdict.

### 2026-12-30, after the merges: classification stalls closed

"Stalls" were slow jobs, not lost ones. Classification sorts unmatched provider labels into feeds with
a queued model call per batch of 12, and the run has about 30 minutes for all of them. In the two
failed runs of 12-26, a job took from about 1.5 to more than 10 minutes, one after another. All five
batches the next run repeated (including the three that had timed out) returned their stored result
at once, so those had finished. Why one call takes minutes longer than another is not known: the run
log holds no per-job timing from the Worker.

Both effects are covered, neither yet seen on a live run: #3760 waits on 4 jobs at once, and
`remedy-interactive-recovery.yml` (added 12-29) publishes a result that arrives after the wait.

**Rule for any feed-health fix:** it is done when a production run log or the stored records show
the new behaviour. Until then it stays in "Open follow-ons". A weekly Paseo schedule
(`citypods-feed-health-followups`, Mondays) runs those checks; the daily `citypods-feed-health`
schedule triages open tickets.

### 2026-12-30 (no open ticket; follow-on check)

No feed-health issue was open, and the latest audit (run 52604978287) filed and held nothing. A
survey of all 49 record stores found only known kinds of audio failure. Two follow-ons failed their
check. #3864 and #3868 merged the same day.

| Found by | Root cause | Outcome |
|---|---|---|
| The absent-file follow-on: all 20 recordings still `rate_limited`, several tried again after #3763 merged (Audio run 52681172746) | The same URL probes as `gone` from a laptop, so the runner's probe was probably answered without the archive's `AccessDenied`. Inferred: the answer was not logged | #3836 asks the Granicus Worker when a runner's 403 cannot be read, and logs both answers |
| The cache follow-on: 11.2 GB in use | CodeQL default setup saves an overlay database per language on every push to `main`: 36 entries, 4.0 GB | #3837 keeps only the newest per language |

**Rule for publisher probes:** a check that passes from a laptop can fail on a runner, whose 403s
differ. Confirm such a fix on a production run, and log what the publisher answered.

### 2026-12-29, after the merges (#3793)

Audit run 52542524719, on the merged #3782 and #3783, filed #3793 and held one roster finding. The
Pflugerville finding was gone. The fixes are in #3795, open when written.

| Finding | Root cause | Outcome |
|---|---|---|
| `membership-source-empty`, Gainesville (#3793) | One connect timeout, after the client's own retries; the page loads normally. The check was not held by the confirm gate | #3795 gates it. #3793 closes on the next audit that reads the page |
| `roster-mismatch`, Denton Board of Ethics (held) | Denton's board page lists members holding over past their term, and we dropped them. Two others last attended 09-14, before the list's newest term | #3795 counts holdovers and ignores minutes older than the newest term |

**Decided 2026-12-29.** A one-day delay before a roster problem files a ticket is fine, so
`membership-source-empty` stays behind the confirm gate. Audit run 52560591629, on #3795, closed
#3793, filed and held nothing, and left no feed-health ticket open. It took 26 minutes.

### 2026-12-29 (no open ticket)

Both tickets open on 2026-12-28 (#2781, #3755) closed on that evening's audit (run 52402546525).
#3864 and #3868 merged the same day.

| Found by | Root cause | Outcome |
|---|---|---|
| The audit holding `roster-mismatch` for Pflugerville | Legistar was right: two council terms ended (11-20 and 12-23) after the newest roll call (11-17). The check compared today's list with older minutes, so each election would file a ticket. `query_members` also added both people back into the speaker-naming roster | #3782: a member the source shows as departed is not missing |
| The cache follow-on | #3759's six-hour key still saved up to 7 GB a day; usage was 10.86 GB | #3783 deletes all but the newest `build-state` cache |

**The audit is fast again** (#3746): 35 minutes, down from 99–115 (feed checks 1720s, cross-source
and enclosure checks 155s).

**Cache after the merge.** A manual run of `prune-state-cache.yml` (52542518372) left one
`build-state` entry and 7.1 GB in use, down from 10.86 GB.

**Rule for roster checks:** minutes are older than the list they are compared with. Attendance only
shows a list is stale if it postdates what the source says about that person.

### 2026-12-28, third pass (the second pass's unfinished items)

| Problem | Root cause | Outcome |
|---|---|---|
| Audit takes about 99 minutes | Embedded-chapter tags were read from storage one at a time, for about 18,000 recordings. Two earlier fixes (#3535, #3606) targeted the wrong step | #3746 reads 10 at a time |
| Actions cache nearly full | Every deploy saved a new 1.7 GB state copy under its run id | #3759 changes the key every six hours |
| Remedy run hit its deadline | Batches waited one after another | #3760 waits on 4 at once |
| 20 recordings `rate_limited` | `archive-video.granicus.com` answers 403 `AccessDenied` for a file it does not hold, as it does for an invented name | #3763 records them as gone. This replaces the second pass's plan to settle the San Antonio ones on 2026-12-30 |

Also checked: 28 meetings with a bad part are published as partial, all with audio. The damaged
Denton, Fort Worth and Travis County files (`moov atom not found`, or far shorter than declared) do
download, so they are not missing: leave them on the monthly retry. Probe a source through the
pipeline resolver; a URL with its signature stripped answers `Access Denied` for a file that exists.

### 2026-12-28, second pass (#2781, the only open ticket)

#3864 and #3868 merged the same day.

| Population (228 in the last audit) | Root cause | Outcome |
|---|---|---|
| 178 San Antonio `timeline-cache` | Migrated files whose Swagit object is gone (below, 12-27) | #3707/#3713 cleared them: none left after the 08:43 UTC Audio run |
| 12 San Antonio `rate_limited` | Granicus answers 403 for its archive copy | No change. Settle after a third try, due 2026-12-30 (#3698) |
| 37 Austin `source-http-500` | Publisher pages | Already settled by #3698 |
| 1 Travis County, 1 Fort Worth | Publisher files that do not read | No change; below the threshold |

**Decided 2026-12-28.** A failure counts toward `deferred-audio` only from its third try (#3752).
On that day's records this counts 2, so the ticket closes on the first audit after it merges. A
real new fault reaches the tracker about three days later. Without the rule it would have closed
after the 12-30 retries.

Two gaps in the process, both fixed:

- **The ticket could not be triaged from its text.** Its table cell cut the message before the
  "8+ attempts" and "not retried" warnings, it gave no date, and redaction stripped the clip id
  from Granicus links (#3740).
- **Onboarding never tested media** (#3741). Replaying San Antonio with the archive fallback off,
  the new probe fails the City Council feed (2 of 5 missing); 27 feeds took 132s. It has not yet
  run on a GitHub runner, where a publisher may refuse it.

### 2026-12-28: roll-call cross-check

The membership ledger ranks sources, but minutes had only been recorded into it since 2026-12-26,
so there was nothing to rank against. Stored roll calls are now copied in. A name counts when it is
marked present in 2 of the newest 8 meetings, one of them among the newest 2, with at least 4
meetings in the last 180 days, and a roster naming nobody listed is ignored. Removing members on
silence was rejected: one sworn in since the last minutes is in none of them (Denton, December 2026).
Denton reads Legistar and its Granicus boards page; Pflugerville reads Legistar only.

### 2026-12-27 (#3581, #3582, #2781)

#3864 and #3868 merged the same day.

| Ticket | Root cause | Outcome |
|---|---|---|
| Four stale San Antonio feeds (#3581), filed the day after the city merged | Two dead bodies and two event feeds shipped with no `lifecycle`; nothing audited the city before merge | Maintainer's `/stale` PRs (#3659, #3660) resolve it once #3689 lets the audit close it. #3681 audits new feeds on the pull request |
| `unexpected-body` on San Antonio (#3582) | The coverage review excluded 62 ceremonial, test and program rows in prose only. #3639 recorded the Spanish exclusion, not this one | #3680 records a standing rule |
| `deferred-audio` (#2781) | No new defect found. 37 Austin `source-http-500` and 10 Fort Worth `rate_limited` (403) recordings are publisher failures under decided rules; of the other 3 counted, 2 are single publisher files that do not read (Travis County: 2.9s of audio; a Fort Worth one-minute clip) and 1 is a multi-part meeting awaiting its confirming run | No change. The Austin ones settle around late February 2027 |

Replaying the onboarding state through the new check reproduced exactly the four stale feeds.

**Decided 2026-12-27.** The new-feed check stays advisory (not a required check). Publisher errors
(`source-http-*`, `rate_limited`) on meetings over two years old stop counting as `deferred-audio`
backlog after three attempts (#3698). Retries do not change. Accepted risk: an outage that hits only
old files files no ticket. This changes what the tracker counts, not the 2026-12-24 retry rule.

**What the unrestored records also did.** Audio runs started without San Antonio's records, so each
rebuilt the city's agenda text, backups and minutes text from stored files. A short run saved before
finishing, leaving about 350 of 3,774 records with agenda text until a long run restored them
(`audio` owns those blocks, so its push replaces them). #3689 is the fix.

**Checks run 2026-12-27.** `new-feed-audit.yml` passed on a GitHub runner for a Granicus and a
Swagit feed with no Worker proxy (closed probe PR #3694). `remedy-unexpected-bodies` run
52132460693 found no unmatched label, so classify and apply have still not run live since the
12-26 failures. Its verification step passed on `main` locally with the job's variables set.


**Why #3581 did not close (same day).** Audit run 52106294358 ran after the `/stale` PRs merged and
logged `SKIP-CLOSE ... no record store`. `pull_state` restored only what the state manifest lists,
and only whole-file pushes update it. San Antonio's records had only been written by merge pushes,
so the audit ran it with none, and one missing store stops every issue in the catalog from closing.
Audio cleanup reads the same restore, so that city's audio would have read as orphaned once old
enough. #3689 restores unlisted record files. **Check the audit log for `SKIP-CLOSE` before
assuming a fixed ticket will close by itself.**

**San Antonio `timeline-cache` (same day, #2781).** With the records restored, 178 recordings from
2013-2017 showed as failing, each tried once. Swagit's `/download` redirects them to a bucket object
that answers 404, and the next attempt would have marked them `missing`. They are not removed:
`archive-video.granicus.com/sanantonio/<file>` serves 167 of them to the pipeline's User-Agent (the
other 11 answer 403). Fix in #3707. **A 404 on a URL we derived from a redirect is not proof the
publisher removed a recording**: check the publisher's other copies first. That host answers 403 to
a default `curl` or ffmpeg User-Agent, so probe it with `http.USER_AGENT`. #3698 alone will not
close #2781; its simulation predated these records.

**Other cities, same fault (same day).** Every unhosted Swagit recording outside San Antonio (and a
sample of 150 of San Antonio's untried ones) was resolved and probed. Denton had six, under keys
with no site folder; the "publisher stores a 404 page" entry below was this fault, and Granicus has
the files. San Antonio's oldest keys use a 32-digit id (2 of the 150; 12 had the UUID form). #3713
covers both. The six Denton recordings were already `missing`, so they are rechecked about
2027-01-25. Two Dallas 2026 videos answer 404 on the publisher's own page and have no copy to try.

**Ballotpedia rosters empty (same day, #3702).** Ballotpedia's firewall answers GitHub's runners
with an empty 202 bot challenge (laptops get the page), including for `robots.txt`. The provider
read it as a page with no rows; #3716 reports the refusal instead. The challenge is not worked
around. Ballotpedia is the only City Council roster source for Arlington, Fort Worth and San
Antonio (their official sources cover boards), so the stored rosters stop updating until a
replacement is chosen. Merging a pull request whose text says "close #N", even as "will not close
#N", closes the issue: #2781 closed that way and was reopened.

**Council rosters move to the cities' own pages (decided 2026-12-27, #3723).** Rejected, after
checking each: Legistar (Fort Worth's list was stale), city map layers (accurate, but a second kind
of source to maintain), Ballotpedia's and Cicero's paid APIs, CivicPatch (Texas data from March
2026), Open States and Wikidata (mayors only), OpenCity Record (terms forbid caching), county
election offices (no council lists). Five of the 12 configured sites are Granicus OpenCities with
three card layouts. `expected_seats` makes a wrong count an error; a vacancy therefore needs the
number edited. Denton (403) and Pflugerville (401) refuse their council pages. #3735 adds a
check of rosters against recent roll calls (see the 2026-12-28 entry).

**Lesson for onboarding:** an exclusion only counts when it is in `config/remedy_dispositions.yml`.
A coverage doc that lists exclusions should add the matching entries in the same pull request.

**Stored failures that look stranded but are not.** An aggregate feed's store (Austin's all boards)
can keep an old `error` for a recording its council store has since hosted. Totals count each
recording once (#3488), so check the other stores before treating it as a fault.

### 2026-12-26 (#2781, the only open feed-health ticket)

Compare the stored records with the run logs: a generic code hid three different faults. The fixes
were in an open PR when this was written.

| Population | Root cause | Outcome |
|---|---|---|
| 515 Pflugerville `timeline-cache` | Removed by the publisher; the `missing` verdicts were erased on 2026-12-25 (below) | Expected to be `missing` again on the first Audio run after about 2026-12-26 21:00 UTC. No change |
| 7 Austin and Dallas `deferred` (2009-2019) | Multi-part meetings behind a `complete-empty` timeline marker from July 2026. The concat planner never ran again, and the audio step failed every time. Same class as #3498, one stage earlier | A multi-part failure re-runs the planner |
| 2 Dallas `error` (106 and 121 segments) | FFmpeg refuses a `+` chain of about 100 terms (`Cannot allocate memory`), so a meeting with that many cuts could not encode | Balanced expression. The code is now `ffmpeg-error`, with stderr logged |
| 1 Austin `error` (2011, 19 parts) | Part 104 is video only, so the concat has no stream to map | Such a part now fails the probe. This meeting still cannot publish: see open questions |
| 8 Denton `timeline-cache` (settled) | For 6 the publisher stores the same 1,245-byte object as the recording (the one opened is a "404" HTML page); the other 2 have no `moov` atom | An HTML error page is `missing`. Files without `moov` still settle monthly |
| 8 `corrupt-segment` (2009-2010 Austin, settled) | One part of a multi-part meeting does not decode | No change: see open questions |
| 37 Austin `source-http-500`, 10 Fort Worth `rate_limited` | Publisher errors | No change (decided 2026-12-24 and 2026-12-22). #2781 stays open until the Austin ones settle, around March 2027 |

**Decided 2026-12-26.** A multi-part meeting with an unreadable part (missing file, no audio stream
or corrupt audio) is published without it, marked partial. Chosen with the implementation: the same
parts must fail on two separate runs, at least half the parts and at least two must read, and hosted
audio never loses a part on a later check. A sampled Dallas meeting (47 parts) has 2 parts answering
403. Also decided: keep a short failure detail on each record.

### 2026-12-25, evening: records overwritten after a failed download

The Audio run dispatched after #3498 (51824664642) could not download Pflugerville's record file
(`sources/19c2ffe87d08/episodes.json`, `AttributeError`). It logged "keeping local copy" with no
local copy to keep, and its final push removed 515 `missing` verdicts and their errors, rewriting
about 600 records. Transcripts, timelines and chapters kept their counts. The same error skipped a
push in the run before. The download handling predates #3498.

- **Fix:** #3506 (merged): an unrestored record file with no local copy fails the run.
- **Recovery:** the next run made a first attempt on each, so a second failure marks them `missing`
  again from about 2026-12-26 21:00 UTC. Until then the feeds can list the dead links and #2781
  counts them. A targeted restore from the older object version was prepared, but the laptop's
  storage key is refused on upload, so nothing was written.
- **Not restored:** `served_duration_seconds` (24 records), `duration` and source duration (11),
  minutes roster and votes (5).
- **To check:** older versions of a record file are in the bucket (`list_object_versions`).
- **Other endpoints (checked 2026-12-25):** no copy found for the removed Pflugerville videos. Tried
  the player page and download URL (404), the Legistar video link ("Unable to get URL for
  archive"), the other publisher views, RSS and a web search. One removed clip (108) has an archived
  player page naming its file; the file's CDN URL returned 403, as did a working control from the
  same laptop, so whether the CDN still holds files is **untested**. Only one removed record is from
  2024 and none from 2025 or 2026.

### 2026-12-25 (#2781, #3496)

| Ticket | Root cause | Outcome |
|---|---|---|
| `deferred-audio` (#2781): 16 of 55 failures were not being retried, some since June | Two ways to drop out of the audio queue. A meeting that had left the provider listing was only processed for a repair flag, not for a failed encode. A record with a hosted file kept a `complete` stage marker, so a later failure never made it a candidate. Attempts never rose, so these never settled. #3489's one retry could not reach them either | #3498: delisted meetings with an open failure are processed, and a stored failure re-dirties its stage |
| `dead-enclosure` (#3496): two publisher links answering 404 | Publisher removed the files | Self-resolved: the audio job marked both `missing` (#3409) and the feeds stopped serving them. Nothing changed |

The other open failures are retrying as designed: 27 Austin `source-http-500` (keep the 8-try rule,
decided 2026-12-24) and 10 Fort Worth `rate_limited` (settle at 16 tries). The Austin ones settle
around March 2027, and #2781 stays open until then.

To find failures that are not being retried, compare `audio.last_attempt` across the stored
records; the attempt count alone does not show it.

### 2026-12-24 (#3482, #3322, #2781)

#3488 and #3489 merged 2026-12-24.

| Ticket | Root cause | Outcome |
|---|---|---|
| `deferred-audio` (#2781) said 104 failing; 70 recordings were | Totals were summed per source, and Austin's combined and City Council stores hold the same 38 recordings | #3488: count unique recordings, and link examples per error code |
| 39 of the 70 were a bare `error` | Swagit answers HTTP 500 for the video page itself (Austin, 2008-2009). The page is broken at the publisher; nothing to fix here | #3488: stored as `source-http-500`. Decided 2026-12-24: keep the 8-try rule |
| 19 `timeline-cache` recordings still waiting after their fixes merged | A stored failure waits out its backoff (up to 30 days) even when the code that failed it changed. Earlier triage needed manual resets for the same reason | #3489: `AUDIO_HANDLING_REVISION` gives each older failure one retry. **Bump it with any fix that could let a failing recording succeed** |
| `agenda-quality` (#3322) | Both remaining rows are view-9 duplicates of recordings whose view-5 copy is accepted | Prune applied 2026-12-24 after that wait (run 51603126950: 1,765 records removed, archived under `state/archive/pruned-duplicates/`) |
| Stale `fort-worth-tx-public-info-meetings` (#3482) | An event-driven feed with a ~4 day median and earlier gaps of up to 323 days | Paused to 2027-02-01 (#3484). Threshold changed as below |

**Stale-rule back-test.** Replaying every active feed's stored dates over the last three years
(a "false alarm" is a gap that would have filed `stale` and later ended with a new meeting):

| Threshold | False alarms | Feeds affected |
|---|---|---|
| Current: max(45 d, 5 x median gap) | 57 | 23 |
| Floor raised to 75 d | 36 | 19 |
| Also at least min(180 d, 1.25 x longest gap in 3 years) | 19 | 14 |
| Also at least 1.25 x longest gap in 3 years, no cap | 13 | 12 |

The median feed's threshold moves from 140 to 149 days under the 180-day version. The cost is slower
detection of a broken filter on feeds that have had long gaps before. Decided 2026-12-24: the
180-day version.

**Publisher server errors.** Decided 2026-12-24: `source-http-<status>` failures keep the 8-try
settling rule; they are not settled sooner or treated as missing.

### 2026-12-23 (#3437, #3322, #2781, #3457)

#3864 and #3868 merged the same day.

| Ticket | Root cause | Outcome |
|---|---|---|
| `unexpected-body` on three Fort Worth recordings (#3437), all already `not_pursued` | Only the remedy flow read `config/remedy_dispositions.yml`, so a decided label stayed a finding forever. Two also looked new because the archive holds the old doubled one-word label | #3465. Decided 2026-12-23: a decision covers recordings published on or before `decided_at`; newer ones are still reported |
| `deferred-audio` (#2781) showed 23 episodes while the store held 658 open failures | A manual run with `issue=3453` audited one source and overwrote the catalog-wide total | #3465: a scoped run never files or rewrites `deferred-audio` or `dead-audio` |
| #2781 could not close for about a year | A non-transient failure waits 30 days between tries and was settled only after 16. Example: Austin `videos/45376` answers HTTP 500 every time | #3466. Decided 2026-12-23: settle non-transient codes after 8. Recordings at 4 attempts still count until about March 2027 |
| Dead links on older episodes found only by hand (#3457) | The probe was manual and looked at the newest three per feed; a daily run without it would also have closed the issue | #3470. Decided 2026-12-23: 200 probes a day |
| `agenda-quality` on Bid Opening (#3322) | Two duplicate view-9 records; the kept copies are accepted | Decided 2026-12-23: apply the duplicate prune after a matching dry run. Every apply attempt timed out waiting for writers; fixed in #3480 and applied 2026-12-24 |

The first full audit with these changes (run 51517772244, 2026-12-24) closed #3437, showed 104
episodes under `deferred-audio` (658 before) with 36 settled, probed 200 of 19,510 served links,
and filed #3482 (`fort-worth-tx-public-info-meetings` stale: no matching recording listed since
2026-11-09).

**Prune safety (#3480, merged 2026-12-24).** The prune workflow waited for every record-writing workflow to be
idle, which never happened. The wait could not simply be dropped: the merged record push re-adds
any record a run still holds, so a run that pulled before a prune restored what it removed. #3480
lists removed UIDs for the push to drop, marks each kept record with what it absorbed so an older
copy cannot overwrite it, and then removes the wait. Only code with #3480 honours either.

The prune was applied on 2026-12-24 (run 51603126950), about seven hours after #3480 merged:
1,765 records removed (1,742 Fort Worth, 3 Arlington, 20 Pflugerville), 2 Fort Worth kept because
their transcripts fit a different cut. A follow-up dry run planned none. The next audit (run
51616069180) closed #3322 and #3482 (that feed paused until 2027-02-01, #3484), leaving only
#2781 open, with 93 episodes waiting to retry.

Operational notes:

- GitHub keeps one pending run per concurrency group. Dispatching a maintenance workflow in the
  `audio` group cancels whichever run is already waiting, so wait for the group to be idle.
  `prune-duplicate-uids.yml` has its own group and can be dispatched at any time.
- `issue=<n>` on `audit.yml` scopes the audit to that issue's sources; do not read its aggregate
  counts as catalog totals.

### 2026-12-22, second pass (#3406, #3407, and failures no check reported)

PR numbers marked "open" in this section and in the update log were not merged when written.

| Finding | Root cause | Outcome |
|---|---|---|
| 515 Pflugerville recordings failing as `timeline-cache` for months, in no ticket | The publisher deleted them (404; Legistar says "Unable to get URL for archive"). A permanent 404 shared a code with transient fetch failures, so it retried forever and the dead URL stayed in the feed (283 of 448 City Council enclosures) | #3409: `missing` verdict, withheld, 30-day recheck |
| The same failures reached no ticket | `deferred-audio` counted an allow-list of codes | #3410 (open, on #3404): every retried code counts |
| #3406, #3407 (`a94cc20d5cd0e5bb`, `7bf73314d5f7927b`; one clip under two views) | The recording holds 79s of audio for a 4h video. The source cache rejects a copy under 50% of the declared duration, so it cannot be replanned | Decided 2026-12-22: keep short audio from a size-verified download and judge it against the declared duration (#3417, open) |
| 35 hosted episodes marked `available` with decoded audio under 90% of the declared duration (20 under 50%) | The planner's partial-source check (GH#851) takes `min(container, declared)`. On the audio-only cached copy the container length is the audio length, so the check compares the audio with itself and cannot fire | Decided 2026-12-22: recheck them. Source files then showed: 18 of 36 were our own cut-off copies, 17 (Fort Worth) have a short audio track at source, and one only looked short because its source has timestamp gaps. Flagging repairs the first and marks the second |

To find silent failures, group every record's `audio.error` across the catalog
(`citypods.statesync.fetch_remote_records`); do not rely on the open tickets.

### 2026-12-22 (#2781, #3320-#3324, #3391, #3392)

| Ticket | Root cause | Outcome |
|---|---|---|
| Same findings closed and re-filed (#3302-#3304 then #3322-#3324) | An unreachable provider skips every other check, and the reconciler read the silence as "resolved" during the #3315 outage | Fixed in #3394 |
| Timeline mismatch on Bid Opening `2435bec9c3de3971` (#3323, #3324, #3391) | The source was fetched short (183s of a 224s plan); the encode guard only rejected output under 50% of plan | #3395; replanned and rematerialized 2026-12-22 |
| ~1.0s tail shortfall on damaged 2016-2017 recordings (#3323, #3324, #3391) | Some MP4s carry about 1.012s of AAC priming their edit list says to skip. The source cache copied them into Matroska, which drops that instruction, so the planner measured 1.012s more than a direct render produces | #3402. The threshold stays at 1.0s |
| `agenda-quality` on Bid Opening (#3322) | DOCX/PPTX served as HTML; fixed in #3269 but stored rejections were still in backoff | #3398 (extractor revision) |
| `deferred-audio` (#2781) | Three populations: pre-#3037 `truncated` false positives (reset 2026-12-22); old Granicus clips returning 403 through both direct and Worker fetch, classed `rate_limited` and retried forever; old Swagit episodes `deferred` at 9 attempts | Maintainer decision: settled after 16 attempts and retried monthly (#3404) |
| Stale `fort-worth-tx-infrastructure-and-growth-committee` (#3320, #3321) | Committee cadence not yet established | Paused in #3386 |
| `unexpected-body` (#3392) | The audit run started before the #3384 pins merged | Closes on the next audit |

Operational notes:

- An unscoped `timeline_repair` dispatch probes the whole catalog: the 2026-12-22 run took 3h40m,
  close enough to the daily cron to be cancelled by it. It persists only at the end of the run.
- Granicus media returns CloudFront 403 to a maintainer laptop, and the Worker proxy credentials
  exist only as Actions secrets. To probe source files, run a script in Actions through the proxy
  (a temporary push-triggered branch works), or read run logs and stored records.
- Three damaged recordings behind the 1.0s findings hold far less audio than their video (for
  example 79s of 4h). #3417 keeps a size-verified copy and compares it with the declared duration;
  two such runs publish it marked partial. The older hosted episodes in the table above are not
  flagged, so their question stays open.
- Fort Worth holds duplicate records from clips listed under several views, which also
  double-count some record-based findings. The 2026-12-22 prune dry run planned 1,744 removals;
  135 of the removed copies hold the only transcript of their meeting. #3439 moves such
  work to the kept record and archives every removed record; apply has not been run.
- Fort Worth's archive repeats each name in a hidden link, so stored titles and bodies read "A A"
  until refreshed (#3416, open). Match them with `bodies.undoubled` / `body_key`, never raw strings.
- A full local `--dry-run` audit is impractical for the same reason; read the latest `audit.yml`
  run log instead.

---

## 8. Update log

This log records merged changes to the feed-health process (audit code, checks, thresholds,
reconciliation/issue format, labels, gates, workflows, commands, artifacts) **and** changes to the
underlying tasks whose persisted output those checks inspect (provider fetch/error classification,
record/state schema, audio materialization/availability, timeline/audio/chapter stages, agenda/OCR/
roster extraction). Add a new row at the bottom for every such change, in the same PR that changes
the behavior; if the change also alters the design described above, update that section too.

Rules for entries:

- Date is UTC; use the PR that actually introduced the behavior, and link the relevant doc/review
  when one owns the design.
- State the **feed-health effect** (new/changed/removed check or field, threshold/severity, issue
  behavior) and the **backfill story** if a pipeline version or stored artifact changed: whether
  existing records/artifacts are auto-invalidated/reprocessed or left as-is. Follow the repo's
  pipeline-version-bump contract in `AGENTS.md` / `CONTRIBUTING.md`.
- If the change is internal but still touches a producer the audit reads, say explicitly that
  feed-health was verified unaffected (or name the new effect). Do not backfill historical entries;
  use `CHANGELOG.md` and the linked `review/` docs for history before this log.

| Date (UTC) | Change | Surface | Reference | Feed-health effect / backfill |
|---|---|---|---|---|
| 2026-12-21 | Created reference + update log | Docs | `review/74` | None; as-built summary |
| 2026-12-22 | Unreachable feeds keep their rows, `first_seen` and confirm-gate timers; `--issue` runs only touch audited rows | Reconcile, gate | #3394 | An outage no longer closes issues. No stored data change |
| 2026-12-22 | `audit.yml` gains an `issue` input and queues instead of cancelling a running audit; repair guidance names the input | Workflow, issue body | #3394 | Repairs finish in scope. No stored data change |
| 2026-12-22 | Encode guard holds decoded-basis timelines to within 2s of plan | Audio materialization | #3395 | Short renders back off as `truncated` (counts toward `deferred-audio`) instead of filing `timeline-*`. Existing audio left as-is |
| 2026-12-22 | `AGENDA_TEXT_EXTRACTOR_REVISION`: format rejections from an older extractor skip backoff once | Agenda extraction | #3398 | Stored HTML-format rejections reassess on the next run; accepted artifacts left as-is |
| 2026-12-22 | Source-cache copies drop packets before time zero (MP4 priming) | Audio materialization, silence planning | #3402 | Stops false ~1s `rendered-duration-mismatch`. No version bump; affected plans are corrected on replan |
| 2026-12-22 | Granicus clips listed under several views are fetched as one meeting, keeping the first view's row | Provider fetch, duplicate prune | #3413 (replaces #3403, closes #3399) | No new duplicate records. Stored duplicates stay, and record-based findings can still count both, until `prune-duplicate-uids.yml` is run with apply |
| 2026-12-22 | Audio failing 16+ times is `deferred-audio-settled` (report only) and retried monthly | Check, backoff | #3404 | Settled episodes no longer hold `deferred-audio` open. No stored data change |
| 2026-12-22 | Stored-data checks run for unreachable feeds, and their rows can update and close | Audit, reconcile, gate | #3405 | Agenda, roster, timeline and embedded-chapter checks continue through outages. No stored data change |
| 2026-12-22 | Holiday notices ("No Bid Reading Scheduled") are accepted short notices; extractor revision 3 | Agenda extraction | #3408 | Stops a recurring `agenda-quality` rejection. Stored placeholder rejections reassess once |
| 2026-12-22 | A source answering 404/410 on a repeat attempt, with no hosted audio, is `missing` | Audio materialization, availability | #3409 | Removed recordings leave the feeds and the failing population. No version bump; stuck records reclassify when their backoff expires or is reset |
| 2026-12-22 | `deferred-audio` counts every retried error code (except `dead`, `media-too-large`, withheld) and lists them | Check | #3410 | More failures reported, including `timeline-cache` and `corrupt-segment`. Thresholds unchanged. No stored data change |
| 2026-12-22 | Granicus hidden-link copies of meeting names are skipped; Fort Worth selectors use single names | Provider fetch, feed selection, UID pinning | #3416 | Body labels in findings stop doubling. IDs and audio unchanged; stored labels refresh on the next discovery |
| 2026-12-22 | A size-verified Granicus download keeps short audio, judged against the declared duration | Source cache, silence planner | #3417 | Replaces a permanent `timeline-cache` retry with a confirmed-partial verdict after two runs. No version bump |
| 2026-12-22 | The duplicate prune moves a duplicate's work to the kept record before removing it and archives the record | Prune script, orphan GC live set | #3439 | Record-based findings stop counting copies once applied. Archived non-audio files stay referenced; no version bump |
| 2026-12-22 | Each stale batch is one issue with a line per feed; `/stale` names feeds or `all` and makes one PR | Audit reconciliation, `/stale` command and workflow | this PR | The sub-issue layout filed one issue per feed, so a shared cause (GH#3418) arrived as 18 issues |
| 2026-12-22 | Granicus copies under 90% of the declared length are size-verified, and hosted short recordings can be flagged for a replan | Source cache, repair flags | this PR | Short recordings gain the partial notice after two runs; silence inside the audio track does not count against them. No version bump |
| 2026-12-23 | A direct Granicus copy shorter than the source file's audio track is fetched again through the Worker | Source cache | this PR | Stops publishing cut-off downloads. Of 13 copies 1-10% under the listed length, 9 looked cut off against the source header. A later re-read showed 2 were; 7 have gaps in the source (the header counts timestamps, the planner counts samples; one confirmed by frame count, six inferred). No version bump |
| 2026-12-23 | The source-length check covers direct files from every provider, with a second read where there is no Worker | Source cache | this PR | Sampled 310 Swagit and all CivicPlus/CivicClerk copies with a source duration: one CivicClerk copy was cut off. No version bump |
| 2026-12-23 | Recorded dispositions suppress `unexpected-body` for recordings up to the decision date; doubled one-word archive labels match | Check | #3465 | #3437 closes on the next audit. No stored data change |
| 2026-12-23 | Scoped runs never file or rewrite `deferred-audio` / `dead-audio` | Reconcile | #3465 | Catalog totals survive `--city` and `--issue` runs. No stored data change |
| 2026-12-23 | Non-transient audio failures settle after 8 attempts instead of 16 | Check, backoff | #3466 | Fewer recordings hold `deferred-audio` open. No version bump; records at 8+ settle on the next audit |
| 2026-12-23 | Daily 200-link enclosure rotation with stored probe state; `dead-enclosure` is one row per source and leaves the confirm gate | Check, workflow, storage | #3470 | New findings for dead links on old episodes, starting with removed Pflugerville files. The provider re-resolve step is removed |
| 2026-12-23 | A meeting with an open audio repair is processed even after it leaves the provider listing | Audio candidate selection | this PR | Repair flags on delisted meetings were silently ignored (one Travis County copy, 27 min short). No stored data change |
| 2026-12-24 | `deferred-audio` / `dead-audio` count unique recordings; the issue links examples per code; publisher 5xx is `source-http-<status>` | Check, issue body, error classification | #3488 | Totals drop where two stores hold one recording. No stored data change |
| 2026-12-24 | The duplicate prune leaves the `audio` concurrency group | Workflow | this PR | Applying a prune no longer waits for Audio or cancels a waiting run. No stored data change |
| 2026-12-24 | A failure stored under an older `AUDIO_HANDLING_REVISION` is retried once | Backoff, record field `audio.error_revision` | #3489 | Existing failures (~140) are retried once after merge. No re-encode or invalidation |
| 2026-12-24 | A cached state file is checked against its bucket object, not only the manifest | State restore | this PR | Site builds had been rendering old records for most sources, so verdicts and repairs did not reach feeds. The first restore after merge downloads the record files again |
| 2026-12-24 | `stale` waits 1.25× the feed's longest gap of the last three years, up to 180 days | Check, stale hints | this PR | Fewer stale findings on irregular feeds; a broken filter on one is noticed later. Open lines it now clears tick on the next audit. No stored data change |
| 2026-12-25 | Stored audio failures are retried for delisted meetings and past a `complete` stage marker; `deferred-audio` reports failures untried for 45+ days | Audio candidate selection, stage dirtiness, message | #3498 | Stranded failures (16 on 2026-12-25) are retried on the next Audio run. No version bump or stored data change |
| 2026-12-25 | One failure untried for 45+ days files `deferred-audio` by itself | Check threshold | #3498 | A stranded failure can no longer hide under the backlog threshold or behind the settled count. No stored data change |
| 2026-12-25 | A record file that cannot be downloaded, with no local copy, fails the run | State restore | #3506 | Stops a failed read from erasing verdicts and errors. No stored data change |
| 2026-12-26 | Cut filters are balanced expressions; multi-part meeting failures re-run the planner; audio-less parts fail the probe; a publisher HTML error page is `missing`; ffmpeg failures are `ffmpeg-error` with stderr logged | Audio render, stage dirtiness, concat planner, source removal check, error code | this PR | Recordings that failed on every attempt can render or settle. New `ffmpeg-error` code in place of bare `error` (same 8-try settling). `AUDIO_HANDLING_REVISION` 3 retries every stored failure once; no re-encode of hosted audio |
| 2026-12-26 | A multi-part meeting is published without parts that are missing, silent video or corrupt, once two runs agree; `audio.error_detail` stores the failure message | Concat planner, availability, stage dirtiness, record field | this PR | Such meetings leave `deferred-audio` and publish with the partial notice. `error_detail` is new and optional. `AUDIO_HANDLING_REVISION` 4 retries stored failures once; hosted audio is not re-encoded |
| 2026-12-26 | The audit fetches a Swagit or Granicus listing once for all feeds that share it | Audit run | this PR | Same findings, far fewer provider requests (San Antonio alone was fetched 27 times at about a minute each). A failed fetch is not cached. No stored data change |
| 2026-12-26 | Remedy verification gets 15 minutes (was 9) and the classify step 48 (was 40) | `remedy-unexpected-bodies` | this PR | Run 51998804053 accepted 15 proposals, hit the 540 s pytest limit, reverted them and opened no PR |
| 2026-12-26 | Remedy verification runs without the job's deadline and credentials | `audit_remedy` | this PR | Run 52015876224 finished pytest in time and failed 6 tests that read `REMEDY_DEADLINE_EPOCH`. Open: its proposals would add San Antonio's Spanish copies to the English feeds, against `san-antonio-coverage-2026-12.md`; nothing records that exclusion |
| 2026-12-26 | Recorded decisions can be a standing label pattern; San Antonio's Spanish copies are excluded by one | `remedy_dispositions`, `unexpected-body` | this PR | Maintainer decision. Per-label, dated entries could not cover 1,347 copies or future ones |
| 2026-12-26 | `audit_all` parses each source record store once per run | Audit run | this PR | The run is CPU-bound: a source's records (up to 360 MB) were re-parsed for every feed sharing it, up to 72 times, and the garbage drove full collections over a multi-GB heap. Corrects the row above: the shared listing fetch did not shorten the run (115 min on 12-26) |
| 2026-12-26 | The confirm-before-open gate keeps first-bad times in the bucket instead of the Actions cache | Audit workflow, `audit_confirm` | this PR | The cache is at its 10 GB cap (four 1.7 GB `build-state` entries), so the tiny pending file was missing in 2 of the last 6 runs and held findings restarted their 12 hours |
| 2026-12-27 | Pull requests that add feeds run `stale`, `drift` and new-source `unexpected-body` on them | New workflow and script | #3681 | Onboarding faults fail the PR instead of filing issues. No stored data change |
| 2026-12-27 | San Antonio's ceremonies, test rows and non-meeting programs are excluded by a standing rule | `remedy_dispositions`, `unexpected-body` | #3680 | #3582 closes on the next audit after merge. No stored data change |
| 2026-12-27 | State restores include record files the manifest does not list; the audit names any source it could not restore | State restore, audit run | #3689 | A new city is audited with its records and no longer blocks closing. No stored data change |
| 2026-12-27 | Publisher errors on meetings over two years old are settled after three attempts | `deferred-audio` count, `records` | #3698 | #2781 can close; settled ones are listed in the report-only finding. Retry timing and stored data unchanged |
| 2026-12-27 | A Granicus recording whose Swagit object is missing resolves to Granicus's archive copy | Swagit resolver, media proxy Worker, `AUDIO_HANDLING_REVISION` 5 | #3707 | About 167 San Antonio recordings can host instead of becoming `missing`. Stored failures retry once; hosted audio is not re-encoded |
| 2026-12-27 | The archive fallback also covers Denton's keys and San Antonio's 32-digit ones | Swagit resolver, media proxy Worker, `AUDIO_HANDLING_REVISION` 6 | #3713 | More migrated recordings can host. Stored failures retry once; `missing` ones wait for their 30-day recheck |
| 2026-12-27 | Arlington, Fort Worth and San Antonio council rosters come from city pages; a wrong seat count is an error; a page snapshot replaces Ballotpedia | `citycouncil` provider, `query_members`, `membership-source-empty` | #3723 | #3702 closes on merge. Stored claims are kept; earlier dates answer as before |
| 2026-12-28 | Recent roll calls are a second source for council rosters: they add attendees a roster source lacks and never remove anyone; the audit files `roster-mismatch` | `membership.py`, enrich, audit, `audit_confirm` | #3735 (open) | Stored roll calls (last 365 days) are copied into the ledger. Expected first finding: Pflugerville, whose Legistar list lacks two attending members. `query_members` has no production reader yet |
| 2026-12-28 | `deferred-audio` leads with its warnings, adds a per-code and per-source table with settle and retry figures, and links player pages | Check message, issue body | #3740 | Same findings and thresholds. The issue body updates on each audit while retry dates move; no comment. No stored data change |
| 2026-12-28 | The new-feed pull-request check probes a spread of each feed's recordings | `check_new_feeds`, `http.probe_source_media` | #3741 | Unfetchable media is reported before merge, not as `deferred-audio` after. Advisory. No stored data change |
| 2026-12-28 | `deferred-audio` counts a recording only from its third failed try | Check threshold | #3752 (open) | Ordinary retries no longer file or hold the ticket; a new fault shows about three days later. No stored data change |
| 2026-12-28 | A 403 `AccessDenied` from `archive-video.granicus.com` means the file is gone, not throttled | `probe_source_media`, source cache | this PR | 20 recordings (San Antonio 2014-17, Fort Worth 2008-20) were retrying as `rate_limited`. An invented file name there gets the same answer, and a real file downloads |
| 2026-12-28 | The remedy waits on 4 classification batches at once | `remedy_unexpected_bodies` | this PR | Run 52015876224: batches ran serially, two hit the 10 minute wait, and batches 15 to 24 failed on the shared 30 minute deadline without being tried |
| 2026-12-28 | The build-state cache key changes every six hours, not every run | `deploy`, `search`, `asr-bench` | this PR | About 20 deploys a day each saved 1.7 GB, keeping the 10 GB cache full and evicting small entries. The bucket stays the source of truth; an older warm start only downloads more |
| 2026-12-28 | Embedded-chapter tag reads run 10 at a time, and the audit prints phase timings | Audit run | this PR | The root cause of the long run: about 18,000 recordings, one or two serial B2 reads each (390 ms serial, 29 ms with 16 in parallel, measured). Corrects the 12-26 rows: neither the shared listing fetch nor parsing once shortened CI (99 min on 12-27) |
| 2026-12-30 | A 403 from Granicus's archive that does not show `AccessDenied` is asked again through the Granicus Worker | `probe_source_media`, source cache, silence planner, `AUDIO_HANDLING_REVISION` 7 | #3836 | Absent archive files can settle as `missing` from GitHub runners. Stored failures retry once; hosted audio is not re-encoded |
| 2026-12-30 | The cache prune also removes superseded CodeQL overlay databases | `prune-state-cache.yml` | #3837 | No feed-health finding changes |
| 2026-12-30 | An archive URL that names no file is `gone`; the Worker's own 404 is not | `probe_source_media`, `AUDIO_HANDLING_REVISION` 8 | #3852 | Fort Worth clips with no file settle as `missing`. Stored failures retry once; hosted audio is not re-encoded |
| 2026-12-31 | A migrated Swagit recording missing from both file copies is fetched from the player's HLS stream, checked by decoding | Swagit resolver, source cache, `AUDIO_HANDLING_REVISION` 9 | #3864 | Such recordings host instead of becoming `missing`. Stored failures retry once; `missing` ones wait for their 30-day recheck; hosted audio is not re-encoded |
| 2026-12-31 | A plan that cuts past the end of an unhosted recording's file, as its own header confirms, is `source-changed` and replanned | Audio encode, timeline stage | #3868 | Stops an endless `truncated` retry that would file `deferred-audio`. New error code, counted like other non-transient codes; no backfill |
| 2026-12-31 | A `missing` or `invalid` meeting under 14 days old is rechecked daily | `records.confirmed_dead_recheck_due` | #3881 | A meeting listed before its video is ready publishes within a day of it. No stored data change; verdicts already due are rechecked on the next Audio run |
| 2026-12-31 | A migrated recording is taken from its stream unless the archive answers `ok`; a byte-verified copy stands in for the header in the `source-changed` check | Swagit resolver, source cache, audio encode | #3880 | A runner's refusal stays a retry and no longer becomes `missing`. It does not get the streams hosted |
| 2026-12-31 | `publisher-refused` names a feed with 10 or more never-hosted recordings refused (`rate_limited`, 401, 403) three times or more | Audit, per record store | #3892 | A blocked host files a ticket even when its old recordings have settled. No stored data change |
| 2026-12-31 | Player streams that refuse runners are fetched through the Granicus Worker in batches, paced against the account's daily request allowance | Worker `/v1/stream/`, source cache, `AUDIO_HANDLING_REVISION` 10 | #3886 | Any city's stream-only recordings can be hosted. Stored failures retry once |
| 2026-12-31 | Source existence checks skip the shared session's 403 retries, and a definite answer is kept for the life of the process | `http.probe_source_media`, Swagit resolver | #3903 | Same verdicts for about a quarter of the Worker requests or fewer. A transient error on a check is no longer retried within it; it stays `unknown` and is asked again |
| 2026-12-31 | A `missing` or `invalid` meeting that failed under handling revision 7 or newer is rechecked once when handling changes | `records.confirmed_dead_recheck_due`, timeline stage | #3904 | A shipped fix reaches recordings already written off. About 23 are due at once; older verdicts keep 30 days |
| 2027-01-01 | The stream relay client asks for 15 segments a request, not 30 | `citypods/granicus_stream.py`, `AUDIO_HANDLING_REVISION` 11 | #3906 | Relay calls should stay under the free plan's CPU limit, at twice the requests per recording (not yet measured). Stored failures retry once; hosted audio is not re-encoded |
| 2027-01-01 | Player streams are read only through the Worker relay where it is configured, never directly from the runner | `media._download_audio`, `AUDIO_HANDLING_REVISION` 12 | #3909 | A direct read lost segments and held a provider slot for up to 80 minutes; one shard hosted nothing in 3.4 hours (run 53090063036). A relay failure is `rate_limited`. Stored failures retry once |
| 2027-01-01 | Stream relay uses a 60 MiB batch cap, halves oversized batches, labels failing endpoints, cancels prefetched bodies, and calls `ctx.waitUntil` | `citypods/granicus_stream.py`, `workers/granicus-media-proxy/src/stream.js` | #3911 | High-bitrate streams no longer hit the 2 MiB/segment assumption; failed responses name `chunklist` vs `segments?from=`. No `AUDIO_HANDLING_REVISION` bump |
| 2027-01-01 | Short non-Granicus direct copies are checked against remote audio stream headers (`-select_streams a`) | `citypods/media.py` | #3910 | Stops infinite `timeline-cache` retries on validly short non-Granicus MP4s (e.g. Travis County `90b6c938ddec5858`). No `AUDIO_HANDLING_REVISION` bump; existing settled failures wait for backoff or reset |
