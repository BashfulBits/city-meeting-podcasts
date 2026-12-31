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
| 2026-12-31 | `LLM: daily reports` budget job timed out on 12-30 and 12-31; #3865 targets it | The job succeeds two days running |
| 2026-12-31 | Model-lane logs show `state/run_events/` files back to June being restored on each run; downloads are billed. Confirm, then limit or prune | Measured, and fixed or ruled out |
| 2026-12-31 | review/11's "Swagit tenant-page Worker fallback" row cites the probe script and workflow from #1011, which never merged | The row says so |
| 2026-12-31 | ASR transcribe lost runners three times on 12-25 to 12-27 (memory or disk); none since | A week with none, or traced |
| 2026-12-31 | `granicus-probe.yml` is manual and had no run in the week; ask whether it is still needed | Kept or removed |

## 5. Log

Newest first. Keep an entry short: what was found, what changed, what to check next.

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
