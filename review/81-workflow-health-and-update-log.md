# review/81 — Workflow health: session notes and update log

**Living document.** Read it first in every workflow-health session, so settled questions are not
worked out again, and add a log entry before the session ends. Companion logs:
[`review/74`](74-feed-health-design-and-update-log.md) (feed health) and
[`review/79`](79-llm-dispatch-health-and-update-log.md) (LLM dispatch). Each question has one owner:
feed findings go to review/74, stuck or wasted LLM jobs to review/79, and whether workflows run,
report honestly and stay simple to here.

## 1. Goal

A red run means a person has to act, nothing that matters fails quietly, and there are no more
workflows than the work needs. The rule for red against warning is in
[`.github/workflows/README.md`](../.github/workflows/README.md).

## 2. Daily session

A Paseo schedule, `citypods-workflow-health`, runs at 09:00 America/Chicago. Its workspace title is
`MM-DD Workflow health`.

1. Read this file: the open follow-ons (§4), the settled decisions (§3) and the last log entries.
2. Read issue #3059 and the open pull requests. Do not redo work already in flight.
3. Look for what the issue does not show (§2.1). Trace only causes that are new since the last
   entry; for a known one, check that it stayed fixed.
4. One pull request per cause, with tests and a CodeRabbit CLI review (3 per hour, shared with
   other sessions; a refused run can say to wait 35 minutes).
5. Add a log entry here (§5) in a `docs/` pull request, and merge it once CI is green.

### 2.1 Where to look

| Question | Command or source | Watch for |
|---|---|---|
| What failed | Issue #3059, or `scripts/workflow_health.py --days 7 --dry-run --result <file>` | Compare each failure date with later merges before tracing it |
| Why one job failed | `gh api repos/{owner}/{repo}/check-runs/<job id>/annotations` | Names a timeout or lost runner when the log does not |
| The log itself | `gh api --allow-escape-sequences repos/{owner}/{repo}/actions/jobs/<job id>/logs` | Without the flag it writes nothing |
| Hidden timeouts | `cancelled` runs with "exceeded the maximum execution time" | The health script reports these (#3871) |
| Noisy warnings | `warning` annotations on recent successful runs | The same one in most green runs should be a notice |
| Runtime and clutter | Run durations and `skipped` counts per workflow | A job near its timeout; a trigger that mostly skips |

## 3. Settled decisions

Do not reopen these without new evidence.

| Date | Decision | Why |
|---|---|---|
| 2026-12-31 | The TPU dispatcher stays red while its breaker is open | Failed VMs need a person |
| 2026-12-31 | `llm-deferred-full-prune.yml` is not merged into `llm-deferred-sweep.yml` | The sweep's schedule guard would read a successful prune as a successful sweep and skip |
| 2026-12-31 | The six model-lane workflows stay separate | Separate concurrency groups and failure signals |
| 2026-12-31 | `swagit-probe` keeps its run history, and branch `feat/swagit-transport-probe` its code | A reusable diagnostic for a Swagit block; the other one-off probes were not reusable |

Earlier consolidations (#3729, #3758, #3762, #3805, #3806, #3844, #3877) are in the git history.

## 4. Open follow-ons

When one is done, delete its row and record the result in that day's entry.

| Added | Follow-on | Done when |
|---|---|---|
| 2026-12-31 | ASR transcribe lost runners three times on 12-25 to 12-27 (memory or disk); none since (5.9 days / 15 green runs as of 01-02) | A full week clean (2027-01-03 17:03Z) |
| 2027-01-01 | `Deploy: site build` (`53146183605`, 53m) and `Search index` (`53069321159`, 52m; `53262761286`, 52m on 01-02) lost runners; `deploy.yml` `render` still uses `ubuntu-latest` | PR #3938 merged and next runs stay green; consider pinning `deploy.yml` `render` to `ubuntu-24.04` |
| 2027-01-01 | `LLM: judge audit` (`52408051405`, 12-28) is a "Still failing" row in #3059 due to a runner shutdown | Next Monday run (2027-01-04) clears #3059 |
| 2027-01-01 | `citypods/run.py:4002` ASR preload guard omits non-ASR lanes (masked in prod by `isolates_inference`) | PR #3940 merged |
| 2027-01-02 | Approve & merge PR #3938 (`search.yml` unused steps), PR #3939 (`microsoft-prod.list` notice), PR #3940 (ASR preload guard) | All three merged and verified in next scheduled runs |
| 2027-01-02 | `s3.py` wraps botocore's default `max_attempts=5` inside `_READ_ATTEMPTS=5` (up to 25 GetObject tries per failing key during a B2 outage) | Confirm whether to keep or lower botocore retries on normal reads |
| 2027-01-02 | Confirm keep/remove for rare manual workflows: `judge-audit-promote.yml` (never run), `asr-bench.yml` (last 2026-06-11), `duration-normalize.yml` (last 2026-07-24) | Maintainer confirms keep or remove |

## 5. Log

Newest first. Keep an entry short: what was found, what changed, what to check next.

### 2027-01-02

Issue #3059 (updated 01-02 14:03Z, `cancelled_unchecked: 0`, 5,997 runs since 12-26) listed two
"Still failing" rows: `LLM: judge audit` (`52408051405`, 12-28 runner shutdown; next run Monday
01-04) and `Search index` (`53262761286`, 01-02 06:53Z runner lost at 52m).

New failures on `main` since 01-01:

| Workflow | Runs | Cause | Status |
|---|---|---|---|
| `Search index` | 1 (01-02 06:53Z) | Lost runner at 52m (same as 01-01 `53069321159`) | PR #3938 trims ~24m |
| `Vision: slides` | 1 (01-02 00:13Z) | B2 `InternalError` on `state/record-updates/` in `pull_state` | Transient outage; next run green |
| `LLM: judge` | 1 (01-02 00:33Z) | Same B2 `InternalError` window during `pull_state` | Transient outage; next run green |
| `ASR: diarize` | 1 (01-02 01:43Z) | Same B2 `InternalError` window during `pull_state` (11.3 GB RAM free) | Transient outage; next run green |

The three 01-02 00:13–01:53Z failures hit `state/record-updates/` with B2 `InternalError: internal
incident` after botocore retries (4) × `_READ_ATTEMPTS` (5). `statesync.py` intentionally fails
closed when a record file has no local fallback (#52 append-only invariant), so no safety guard was
weakened; all three workflows recovered on their next run.

Closed follow-ons (verified):
- `LLM: daily reports` `budget` job (#3865): succeeded two days running (`53155801063` 01-01 in
  7m24s; `53306227411` 01-02 in 8m57s; 20m timeout).
- PR #3915 (`run_events/` restore skip): `LLM: chapter titles` dropped from 10,198 files / ~5m07s
  (`53146592446`) to 257 files / ~3m22s (`53305378402`, -97.5%).
- `ASR: diarize` (#3907/#3908): both scheduled runs after merge passed with no OOM (`53169447652`,
  `53279618036`); the sole failure (`53231184511`) was the B2 outage above.
- PR #3917 deleted `granicus-probe.yml` (78 YAML files now) and PR #3918 renamed `r7-diarization.yml`
  to `ASR: speaker publish (R7)`, clearing the earlier collision.

Warnings & runtime telemetry:
- Green-run warning annotations across 11 core workflows showed only `ci.yml`'s
  `disabling apt source microsoft-prod.list for this run`.
- `Search index` (`53208736957`, 43m green) spent 7m55s on `Resource report` (writes `docs/admin/`,
  never uploaded) and 15m50s on `Validate generated feeds` (validates discarded `docs/`), versus
  1m55s building the index.
- `LLM: topic tags` (`tag.yml`) runs 130–134m on a 2h cron (4 cancelled in last 20 runs); noted
  for workload/cadence review with `review/79`.

PRs opened (all CodeRabbit CLI reviewed with 0 findings, awaiting maintainer approval):
- **PR #3938** (`chore/search-drop-unused-render-steps`): remove `Resource report` and `Validate
  generated feeds` from `search.yml` (~24m saved per 4h run, ~2.4 runner-hours/day).
- **PR #3939** (`fix/ci-apt-microsoft-notice`): downgrade `microsoft-prod.list` disable message in
  `scripts/ci/install_ffmpeg_libs.sh` from `::warning::` to `::notice::`.
- **PR #3940** (`fix/asr-preload-guard-from-lane-stages`): drive `citypods/run.py`'s ASR preload
  gate from `LANE_STAGES` instead of a stale exclusion tuple.

Check next: Monday's `LLM: judge audit` run, `ASR: transcribe` reaching 7 full clean days on 01-03,
and PRs #3938–#3940 once approved/merged.

### 2027-01-01

Issue #3059 (last updated 12-31 14:55Z; 06:xx UTC crons lag ~8–10h) listed one "Still failing"
row: `LLM: judge audit` (`52408051405`, 12-28), which was a GitHub runner shutdown signal.

New failures on `main` since 12-31:

| Workflow | Runs | Cause | Status |
|---|---|---|---|
| `ASR: diarize` | 3 (01-01 03:25–06:04Z) | Runner lost / watchdog OOM (402 MB, 220 MB left) | Fixed by #3907, #3908 |
| `Deploy: site build` | 2 (12-31 19:31Z, 01-01 13:38Z) | Runner shutdown (30m) and lost runner (53m) | Watch next runs |
| `Search index` | 1 (01-01 01:28Z) | Lost runner (52m); next run succeeded in 38m | Watch next runs |
| `Issue commands` | 1 (12-31 20:22Z) | `reflection/beam-contributor` 20k cap test assertions | Fixed by #3897 |

Confirmed healthy after 12-31 fixes: zero B2 `InternalError` failures in the six model lanes since
#3872 merged; `ASR: transcribe` has 0 lost runners since 12-27 (5 days clean). Warning annotations
on recent green runs (3 each across 11 core workflows) showed only `ci.yml`'s
`disabling apt source microsoft-prod.list for this run` (3/3).

Found & changed:
- Confirmed the `state/run_events/` restore cost: `LLM: chapter titles` (`53146592446`) restored
  10,198 files in 4m 27s with no `.citypods-state` cache (`review/16` §5.7 measured `run_events/`
  at 8,976 of 9,188 files). Opened **PR #3915** (`fix/enrich-skip-run-events-restore`, CodeRabbit
  CLI reviewed, awaiting maintainer approval) to add `exclude_prefixes` to `pull_state` and skip
  `run_events/` on scoped `enrich` runs.
- Updated `review/11`'s Swagit fallback row to note that PR #1011 closed unmerged (this docs PR).
- Noted workflow-collection inventory (79 YAML files): `ASR: diarize` vs `ASR: diarization (R7)`
  name collision, and `granicus-probe.yml` still awaiting keep/remove confirmation (last ran
  2026-09-15). Also noted the `06:17Z`/`06:41Z` cron lag (~14:30–17:12Z actual start).

Check next: #3865 on `LLM: daily reports` (first scheduled run after merge), #3908 on `ASR: diarize`,
`Deploy: site build` / `Search index` runner stability, and PR #3915 once approved/merged.

### 2026-12-31

Week of 12-24 to 12-31: 5,605 runs, 69 failed on `main`.

| Cause | Runs | Outcome |
|---|---|---|
| TPU dispatch breaker after 3 failed VMs (12-27) | 18 | Red is correct |
| Diarization runner out of memory or shut down | 9 | Fixed earlier (#3747, #3797, #3846) |
| `/apply` commands failing the test suite | 8 | Not recurring |
| B2 `InternalError` in model lanes (12-31) | 6 | #3872 |
| ASR transcribe: lost runners, ledger conflict, failed recordings | 5 | Partly #3876 |
| Deferred sweep, dispatch Worker HTTP 500 (12-27) | 4 | Not recurring |
| One-offs: installs, changelog push race, script bugs, timeouts | 19 | Mostly fixed |

Changed: job timeouts reach the health issue (#3871); a stalled tokenizer download is dropped and
storage reads try five times (#3872); ASR worker jobs are red only for widespread failures and the
provider-align guard is a notice (#3876); the two city-request workflows are one (#3877).

Left to its owner: the dispatch Worker's stuck queue (#3527) belongs to review/79.

Later the same day, with maintainer approval: #3871, #3872, #3876 and #3877 merged, and the 21 runs
of eight one-off probe workflows were deleted (`swagit-probe` kept). A dry run of the health script
on `main` read the whole window with `cancelled_unchecked` 0. Check next: the four changes in
scheduled runs, and `LLM: daily reports`.
