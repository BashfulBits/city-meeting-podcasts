#!/usr/bin/env bash
# review/58 WP6 part B: schedule fallback guard for the Worker-triggered workflows (LLM
# producers and the audio lane).
#
# The dispatch Worker's cron starts each workflow through `repository_dispatch`
# (config/producer_triggers.yml); the workflow's own `schedule:` stays as a fallback for when that
# trigger is off or fails. Run only on schedule-triggered runs, this decides whether the fallback
# is needed: it writes `skip=true` to $GITHUB_OUTPUT when the latest completed
# repository_dispatch or workflow_dispatch run succeeded and STARTED less than
# WINDOW_MINUTES ago. The later steps of the job are conditioned on that output, so a skipped run
# ends green.
#
# Schedule-triggered runs never count as recent work: a run this guard skipped also ends
# "success", and counting it would let one skip justify the next forever after the Worker
# trigger stops. Start time, not completion time, is compared so a long dispatched run does not
# hide a missed trigger in the next cadence slot.
#
# Fail-open: any error (API, auth, parse) logs a warning and leaves skip unset, so the run does
# its normal work; the workflow step also sets continue-on-error so even an unexpected failure of
# this script cannot fail or skip the run. Inputs: GH_TOKEN (the job's GITHUB_TOKEN, needs
# `actions: read`), GITHUB_REPOSITORY, GITHUB_REF_NAME, WORKFLOW_FILE (e.g. tag.yml) and
# WINDOW_MINUTES; optionally DISPATCH_ONLY (above).
set -o pipefail

workflow="${WORKFLOW_FILE:-}"
window="${WINDOW_MINUTES:-}"
repository="${GITHUB_REPOSITORY:-}"
# Only runs on the scheduled run's own branch (the default branch) count: a manual run on a
# feature branch did not do the default branch's work.
branch="${GITHUB_REF_NAME:-}"
if [[ ! "$workflow" =~ ^[a-z0-9][a-z0-9-]*\.yml$ ]] || [[ ! "$window" =~ ^[1-9][0-9]*$ ]] \
  || [[ ! "$repository" =~ ^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$ ]] || [[ -z "$branch" ]]; then
  echo "::warning::schedule guard misconfigured (WORKFLOW_FILE/WINDOW_MINUTES/GITHUB_REPOSITORY/GITHUB_REF_NAME); running normally"
  exit 0
fi
err="${RUNNER_TEMP:-/tmp}/schedule-guard.err"
# Select by start time before checking the conclusion so an older success cannot mask a failure.
filter='[.workflow_runs[]
  | select(.event == "repository_dispatch" or .event == "workflow_dispatch")
  | select(.run_started_at != null)]
  | max_by(.run_started_at)
  | select(.conclusion == "success")
  | ((now - (.run_started_at | fromdateiso8601)) / 60 | floor)'
# A workflow with read-only manual actions sets DISPATCH_ONLY=true so a manual run does not count.
if [[ "${DISPATCH_ONLY:-}" == "true" ]]; then
  filter=${filter/' or .event == "workflow_dispatch"'/}
fi
if ! age=$(gh api -X GET "repos/${repository}/actions/workflows/${workflow}/runs" \
  -f status=completed -f branch="$branch" -f per_page=30 --jq "$filter" 2>"$err"); then
  echo "::warning::schedule guard could not list runs ($(head -c 300 "$err")); running normally"
  exit 0
fi

if [[ -z "$age" ]]; then
  echo "schedule guard: latest completed dispatch for ${workflow} is missing or did not succeed; running as the fallback"
  exit 0
fi
if [[ ! "$age" =~ ^-?[0-9]+$ ]]; then
  echo "::warning::schedule guard got an unexpected age '${age}'; running normally"
  exit 0
fi
if (( age < window )); then
  echo "::notice::Skipping this scheduled run: a dispatched ${workflow} run succeeded and started ${age} min ago (window ${window} min)."
  echo "skip=true" >> "$GITHUB_OUTPUT"
else
  echo "schedule guard: last successful dispatched ${workflow} run started ${age} min ago (window ${window} min); running as the fallback"
fi
