#!/usr/bin/env python3
"""Turn a window of Actions runs into one deduplicated, actionable health issue.

The Actions run list is dominated by runs that never executed. Across four days in December 2026
this repository recorded 166 ``skipped`` runs against 5 real failures, plus 20 zero-job
``startup_failure`` runs -- GitHub refused to start the workflow, so there is no job and no log --
all from one platform change. That mix buries the handful of runs that actually need a person.

This reads the same data and reports only the runs that executed and did not succeed, grouped by
(workflow file, branch), so one regression on one branch is one row and renaming a workflow does
not strand a row under its old name. Failures on branches that are deleted, or whose pull request
is already merged or closed, are counted but not filed; rows whose branch later succeeded are
listed apart as recovered; and a run left without a job lookup by the cap is
marked unchecked instead of showing a bare dash. Everything else is counted by outcome.

Two constraints shape the fetching. A create-filtered search returns at most 1,000 results, so one
wide query per window can silently truncate and report a clean result for data it never saw; the
window is therefore read one day at a time, a day that hits the cap is re-read one hour at a time,
and only an hour that still hits it marks coverage incomplete. And an incomplete window never closes
the issue, because "no failures in the part I looked at" is not "no failures".

Every subprocess goes through an injected ``run_fn``, so grouping and rendering are testable
offline.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

TITLE = "Workflow health"
MARKER = "<!-- citypods:workflow-health -->"

# Conclusions that mean the workflow actually executed and did not succeed. These are the only
# outcomes worth a person's attention.
REPORTED = ("failure", "timed_out", "startup_failure")

# Conclusions that mean no job ran, or that a person replaced the run. Counted, never filed.
NOT_EXECUTED = ("skipped", "cancelled", "neutral", "stale", "action_required")

STARTUP_HINT = (
    "**`startup_failure` has no jobs and no log**: GitHub refused to start the workflow. Look for "
    "a trigger the platform now blocks -- `pull_request_target` in a public repository since "
    "2026-12-02 -- or a ref that was deleted before the run started."
)

# Checks that report on the pull request that ran them. Their failures on a pull request are already
# in front of its author; the same workflow failing on `main` is still reported.
PR_CHECKS = frozenset(
    {
        "CI",
        "CodeQL",
        "Dependency bump smoke",
        "PR Preview",
        "Python compatibility",
        "Worker package smoke",
    }
)

# A create-filtered search is capped at 1,000 results, so a day is read at a time, and one that
# reaches the cap (busy days here pass 1,000 runs) is re-read by the hour. `MAX_DAYS` is one day of
# headroom over `MAX_WINDOW_DAYS` because the window includes both endpoints.
RESULT_CAP = 1_000
PER_PAGE = 100
MAX_WINDOW_DAYS = 30
MAX_DAYS = MAX_WINDOW_DAYS + 2

# Only failures pay for a jobs lookup (one API call each). A week's distinct failures are few; a
# window that is somehow all failures must not turn into hundreds of requests.
MAX_JOB_LOOKUPS = 100

# A job that hits `timeout-minutes` concludes `cancelled`, the same as a superseded run; only its
# annotation tells them apart. Runs shorter than the floor cannot have hit any job timeout here, and
# the cap bounds the requests a week of superseded runs can cost.
TIMEOUT_TEXT = "exceeded the maximum execution time"
MIN_TIMEOUT_SECONDS = 5 * 60
MAX_TIMEOUT_LOOKUPS = 200

# Failures past the lookup cap keep this label so a missing step is never mistaken for
# "no failing step".
UNCHECKED_STEP = "not checked (lookup cap)"


def run(args):
    """Run a command, returning stdout. Injected everywhere so tests never touch the network."""
    return subprocess.run(args, check=True, capture_output=True, text=True, encoding="utf-8").stdout


def _workflow_runs(payload: str) -> list[dict]:
    """Parse one page of the workflow-runs API, tolerating the single-object shape."""
    if not payload.strip():
        return []
    data = json.loads(payload)
    if isinstance(data, dict):
        return list(data.get("workflow_runs") or [])
    if isinstance(data, list):
        return [item for page in data for item in (page or {}).get("workflow_runs") or []]
    return []


def day_windows(since: datetime, until: datetime) -> list[str]:
    """The inclusive list of UTC days to query, newest last."""
    days = []
    day = since
    while day <= until and len(days) < MAX_DAYS:
        days.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return days


def fetch_day(repository, day, *, run_fn=run, per_page: int = PER_PAGE):
    """One day's runs and whether the API's 1,000-result cap cut some of that day short."""
    runs = _fetch_created(repository, day, run_fn=run_fn, per_page=per_page)
    if len(runs) < RESULT_CAP:
        return runs, False
    runs, truncated = [], False
    for hour in range(24):
        window = f"{day}T{hour:02d}:00:00Z..{day}T{hour:02d}:59:59Z"
        batch = _fetch_created(repository, window, run_fn=run_fn, per_page=per_page)
        runs.extend(batch)
        truncated = truncated or len(batch) >= RESULT_CAP
    return runs, truncated


def _fetch_created(repository, created, *, run_fn, per_page: int) -> list[dict]:
    runs: list[dict] = []
    query = f"created={created}&per_page={per_page}"
    for page in range(1, RESULT_CAP // per_page + 1):
        batch = _workflow_runs(
            run_fn(["gh", "api", f"repos/{repository}/actions/runs?{query}&page={page}"])
        )
        runs.extend(batch)
        if len(batch) < per_page:
            break
    return runs


def fetch_runs(repository, since: datetime, until: datetime, *, run_fn=run):
    """Read the whole window a day at a time. Returns ``(runs, truncated)``.

    ``truncated`` also covers a window too wide to enumerate, so a caller can never mistake a
    partly-read window for a clean one.
    """
    days = day_windows(since, until)
    expected = (until.date() - since.date()).days + 1
    truncated = len(days) < expected
    runs: list[dict] = []
    for day in days:
        batch, cut = fetch_day(repository, day, run_fn=run_fn)
        runs.extend(batch)
        truncated = truncated or cut
    return runs, truncated


def fetch_jobs(repository, run_id, *, run_fn=run) -> dict:
    payload = run_fn(["gh", "api", f"repos/{repository}/actions/runs/{run_id}/jobs"])
    return json.loads(payload) if payload.strip() else {}


def branch_exists(repository, branch: str, *, run_fn=run) -> bool:
    """Whether the branch is still on the repository.

    ``matching-refs`` answers 200 with an empty list for a missing branch, so an API error stays an
    error instead of reading as "deleted". It matches by prefix, hence the exact comparison.
    """
    ref = f"heads/{quote(branch)}"
    payload = run_fn(["gh", "api", f"repos/{repository}/git/matching-refs/{ref}"])
    return any(row.get("ref") == f"refs/heads/{branch}" for row in json.loads(payload or "[]"))


def fetch_closed_pr_branches(repository, runs, *, run_fn=run) -> set[str]:
    """Branches whose failures nobody can act on any more.

    That is a branch whose pull request is merged or closed (no open PR on it), or one that never
    had a pull request and has been deleted. One or two lookups per distinct failing branch keeps
    the request count small. A branch with any open PR stays actionable, and so does a fork's
    branch, which is not in this repository to begin with.
    """
    forked = {
        str(item.get("head_branch") or "")
        for item in runs
        if (item.get("head_repository") or {}).get("full_name") not in (None, repository)
    }
    branches = sorted(
        {
            str(item.get("head_branch") or "")
            for item in runs
            if item.get("conclusion") in REPORTED
            and item.get("head_branch")
            and item.get("head_branch") != "main"
        }
    )
    closed: set[str] = set()
    for branch in branches:
        payload = run_fn(
            [
                "gh",
                "pr",
                "list",
                "--repo",
                repository,
                "--head",
                branch,
                "--state",
                "all",
                "--json",
                "state",
            ]
        )
        states = {str(row.get("state") or "").upper() for row in json.loads(payload or "[]")}
        if states and "OPEN" not in states and states & {"MERGED", "CLOSED"}:
            closed.add(branch)
        elif (
            not states
            and branch not in forked
            and not branch_exists(repository, branch, run_fn=run_fn)
        ):
            closed.add(branch)
    return closed


def failure_reason(repository, jobs: dict, *, run_fn=run) -> str:
    """Why the first failed job failed, from its annotations, or ``""`` when they do not say.

    A lost or killed runner leaves no failing step and often no log, so this is the only place the
    cause shows. A lookup that fails only costs the reason, never the report.
    """
    job = next(
        (j for j in jobs.get("jobs") or [] if j.get("conclusion") in ("failure", "timed_out")),
        None,
    )
    if job is None or not job.get("id"):
        return ""
    try:
        payload = run_fn(
            ["gh", "api", f"repos/{repository}/check-runs/{job['id']}/annotations?per_page=100"]
        )
        annotations = json.loads(payload or "[]")
    except (subprocess.CalledProcessError, ValueError):
        return ""
    fallback = ""
    for note in annotations:
        if note.get("annotation_level") != "failure":
            continue
        message = " ".join(str(note.get("message") or "").split())
        if "lost communication with the server" in message or "shutdown signal" in message:
            return "runner lost (often out of memory or disk)"
        if "exceeded the maximum execution time" in message or "has timed out after" in message:
            return "timed out"
        if message.rstrip(".") == "Process completed with exit code 1":
            continue  # every failing command says this; it names no cause
        if message.startswith(("Process completed with exit code", "The operation was canceled")):
            fallback = fallback or message.rstrip(".")
        elif message:
            return message
    return fallback


def _elapsed_seconds(item) -> float:
    try:
        start = datetime.fromisoformat(str(item.get("run_started_at") or item.get("created_at")))
        end = datetime.fromisoformat(str(item.get("updated_at")))
    except ValueError:
        return float("inf")  # unknown duration: look rather than assume it was short
    return (end - start).total_seconds()


def _annotations(repository, job_id, *, run_fn) -> list[dict]:
    try:
        payload = run_fn(
            ["gh", "api", f"repos/{repository}/check-runs/{job_id}/annotations?per_page=100"]
        )
        return json.loads(payload or "[]")
    except (subprocess.CalledProcessError, ValueError):
        return []


def _timed_out_jobs(repository, jobs: dict, *, run_fn) -> bool:
    """Mark every cancelled job that hit its timeout as ``timed_out``, in place."""
    found = False
    for job in jobs.get("jobs") or []:
        # A job cancelled while it was still queued has no steps and cannot have timed out.
        if job.get("conclusion") != "cancelled" or not job.get("steps"):
            continue
        notes = _annotations(repository, job.get("id"), run_fn=run_fn)
        if not any(TIMEOUT_TEXT in str(note.get("message") or "") for note in notes):
            continue
        found = True
        job["conclusion"] = "timed_out"
        for step in job["steps"]:
            if step.get("conclusion") == "cancelled":
                step["conclusion"] = "failure"
    return found


def find_job_timeouts(repository, runs, *, run_fn=run, max_lookups=MAX_TIMEOUT_LOOKUPS):
    """Re-label cancelled runs that in fact hit a job timeout.

    Pull request runs are left alone: their author sees the check, and most are superseded pushes.
    Returns ``(jobs by run id, runs left unchecked)``; the re-labelled runs are changed in place.
    """
    candidates = sorted(
        (
            item
            for item in runs
            if item.get("conclusion") == "cancelled"
            and item.get("event") != "pull_request"
            and _elapsed_seconds(item) >= MIN_TIMEOUT_SECONDS
        ),
        key=lambda item: str(item.get("created_at") or ""),
        reverse=True,
    )
    timed_out: dict = {}
    for item in candidates[:max_lookups]:
        jobs = fetch_jobs(repository, item.get("id"), run_fn=run_fn)
        if _timed_out_jobs(repository, jobs, run_fn=run_fn):
            item["conclusion"] = "timed_out"
            timed_out[item.get("id")] = jobs
    return timed_out, max(0, len(candidates) - max_lookups)


def failing_step(jobs: dict) -> str:
    """Name the failing step, so a grouped finding points at something a person can open."""
    for job in jobs.get("jobs") or []:
        if job.get("conclusion") not in ("failure", "timed_out"):
            continue
        for step in job.get("steps") or []:
            if step.get("conclusion") == "failure":
                return f"{job.get('name')} / {step.get('name')}"
        return str(job.get("name"))
    return "-"


@dataclass
class Finding:
    """One distinct branch where a workflow executed and failed."""

    workflow: str
    branch: str = "-"
    # The workflow file, used to match this row's successes. ``workflow`` is only for display.
    key: str = ""
    count: int = 0
    # Runs of this workflow on this branch that executed, so a repeat offender reads as "10/19".
    ran: int = 0
    commits: int = 0
    latest: str = ""
    sample: str = ""
    steps: dict[str, int] = field(default_factory=dict)
    reasons: dict[str, int] = field(default_factory=dict)
    conclusions: dict[str, int] = field(default_factory=dict)
    recovered: bool = False
    shas: set[str] = field(default_factory=set, repr=False, compare=False)


@dataclass
class Tally:
    """Every run examined, by outcome. Only ``failed`` produces a finding."""

    failed: int = 0
    succeeded: int = 0
    not_executed: int = 0
    pending: int = 0
    ignored: int = 0
    unchecked: int = 0
    lookup_cap: int = MAX_JOB_LOOKUPS

    @property
    def total(self) -> int:
        return self.failed + self.succeeded + self.not_executed + self.pending


def _workflow_name(item) -> str:
    return str(item.get("name") or item.get("path") or "unknown")


def _workflow_id(item) -> str:
    """The workflow file, which stays put when the display name changes."""
    return str(item.get("path") or "").split("@")[0] or _workflow_name(item)


def _current_names(runs) -> dict[str, str]:
    """Each workflow file's newest display name. A ``startup_failure`` run is named by its path."""
    names: dict[str, tuple[str, str]] = {}
    for item in runs:
        key, name = _workflow_id(item), _workflow_name(item)
        if name == key:
            continue
        created = str(item.get("created_at") or "")
        if key not in names or created > names[key][0]:
            names[key] = (created, name)
    return {key: name for key, (_created, name) in names.items()}


def build_findings(
    runs,
    *,
    jobs_for,
    max_lookups: int = MAX_JOB_LOOKUPS,
    closed_branches=frozenset(),
    reason_for=lambda _jobs: "",
):
    """Group reported runs by (workflow, branch) and count everything else.

    Failures of pull request checks, and on already-merged/closed pull request branches, are
    counted as ignored.
    Job lookups go to the workflows with the most failures first, then the newest run within
    them; runs past the cap are marked unchecked rather than shown with a fake dash.
    """
    closed = {str(branch) for branch in closed_branches}
    names = _current_names(runs)
    lookup_cap = max_lookups
    tally = Tally(lookup_cap=lookup_cap)
    reported: list[tuple[dict, str, str]] = []
    latest_success: dict[tuple[str, str], str] = {}
    succeeded: Counter[tuple[str, str]] = Counter()
    for item in runs:
        conclusion = item.get("conclusion")
        if conclusion in REPORTED:
            tally.failed += 1
        elif conclusion == "success":
            tally.succeeded += 1
            workflow = _workflow_id(item)
            branch = str(item.get("head_branch") or "-")
            created = str(item.get("created_at") or "")
            key = (workflow, branch)
            # Same population as the failures, which leave pull request checks out.
            if not (item.get("event") == "pull_request" and _workflow_name(item) in PR_CHECKS):
                succeeded[key] += 1
            if created > latest_success.get(key, ""):
                latest_success[key] = created
            continue
        elif conclusion in NOT_EXECUTED:
            tally.not_executed += 1
            continue
        else:
            # ``None`` is a run that is queued or still in progress.
            tally.pending += 1
            continue
        workflow = _workflow_id(item)
        branch = str(item.get("head_branch") or "-")
        is_pr_check = item.get("event") == "pull_request" and _workflow_name(item) in PR_CHECKS
        if branch in closed or is_pr_check:
            tally.ignored += 1
            continue
        reported.append((item, workflow, branch))

    frequency = Counter(workflow for _item, workflow, _branch in reported)
    ordered = sorted(
        reported,
        key=lambda entry: (
            frequency[entry[1]],
            str(entry[0].get("created_at") or ""),
        ),
        reverse=True,
    )
    found: dict[tuple[str, str], Finding] = {}
    for item, workflow, branch in ordered:
        conclusion = str(item.get("conclusion"))
        step = "-"
        reason = ""
        if conclusion != "startup_failure":
            if max_lookups > 0:
                max_lookups -= 1
                jobs = jobs_for(item.get("id"))
                step = failing_step(jobs)
                reason = reason_for(jobs)
            else:
                step = UNCHECKED_STEP
                tally.unchecked += 1
        key = (workflow, branch)
        created = str(item.get("created_at") or "")
        current = found.get(key)
        if current is None:
            current = Finding(
                workflow=names.get(workflow, workflow),
                branch=branch,
                key=workflow,
                latest=created,
                sample=str(item.get("html_url") or ""),
            )
            found[key] = current
        current.count += 1
        current.steps[step] = current.steps.get(step, 0) + 1
        if reason:
            current.reasons[reason] = current.reasons.get(reason, 0) + 1
        current.conclusions[conclusion] = current.conclusions.get(conclusion, 0) + 1
        sha = str(item.get("head_sha") or "")
        if sha:
            current.shas.add(sha)
        # Keep the newest run as the example: it is the one most likely to still reproduce.
        if created > current.latest:
            current.latest = created
            current.sample = str(item.get("html_url") or current.sample)

    findings = list(found.values())
    for finding in findings:
        finding.commits = len(finding.shas) or finding.count
        finding.ran = finding.count + succeeded[(finding.key, finding.branch)]
        finding.recovered = latest_success.get((finding.key, finding.branch), "") > finding.latest
    # Still-failing rows first: recovered ones are history.
    findings.sort(key=lambda f: (f.recovered, -f.count, f.workflow, f.branch))
    return findings, tally


def _cell(text, limit: int = 120) -> str:
    """Run text goes into a public Markdown table: escape pipes and neutralize mentions.

    Branch names on fork pull requests are chosen by the fork owner, and step names can carry
    event-expanded text, so neither may reach the issue body raw: a `|` would shift columns and
    an `@name` would ping someone from a public issue.
    """
    value = str(text)[:limit]
    for raw, escaped in (
        ("\\", "\\\\"),
        ("|", "\\|"),
        ("[", "&#91;"),
        ("]", "&#93;"),
        ("`", "&#96;"),
        ("@", "&#64;"),
    ):
        value = value.replace(raw, escaped)
    return value


def _link(label, sample) -> str:
    """Only a real https URL from the API is linked; anything else stays inert text."""
    text = _cell(label)
    url = str(sample or "")
    if url.startswith("https://"):
        return f"[{text}]({url})"
    return text


def _counts(counts: dict[str, int], *, code: bool = False) -> str:
    """Render a step/outcome count map, busiest first, showing counts only when needed."""
    parts = []
    for name, count in sorted(counts.items(), key=lambda pair: (-pair[1], pair[0])):
        label = f"`{_cell(name)}`" if code else _cell(name)
        if count > 1 or len(counts) > 1:
            label += f" ({count})"
        parts.append(label)
    return "; ".join(parts) if not code else ", ".join(parts)


def _table(findings) -> list[str]:
    lines = [
        "| Workflow | Branch | Outcome | Failing step | Reason | Failed/ran (commits) "
        "| Latest (UTC) | Example |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for finding in findings:
        latest = _cell(finding.latest.replace("T", " ").replace("Z", ""))
        example = _link("run", finding.sample)
        rate = f"{finding.count}/{finding.ran} ({finding.commits})"
        lines.append(
            f"| {_cell(finding.workflow)} | {_cell(finding.branch)} | "
            f"{_counts(finding.conclusions, code=True)} | {_counts(finding.steps)} | "
            f"{_counts(finding.reasons) or '-'} | {rate} | {latest} | {example} |"
        )
    return lines


def render(
    findings,
    *,
    tally: Tally,
    since: str,
    truncated: bool = False,
    unchecked_cancelled: int = 0,
) -> str:
    """The issue body. Says what it dropped as a count, so absence is not mistaken for silence."""
    lines = [MARKER, f"# {TITLE}", ""]
    summary = (
        f"Runs created since `{since}`: **{tally.total}** total -- **{tally.failed}** executed and "
        "failed"
    )
    if tally.ignored:
        summary += f" (**{tally.ignored}** on pull requests or finished branches, excluded)"
    summary += (
        f", **{tally.succeeded}** succeeded, **{tally.not_executed}** did not execute "
        f"(skipped/cancelled/neutral), **{tally.pending}** still pending."
    )
    lines.append(summary)
    lines.append("")
    if truncated:
        lines.append(
            "> **Coverage is incomplete.** At least one day hit the API's 1,000-result cap, so "
            "this is not the whole window. This issue is left open rather than closed as clean."
        )
        lines.append("")
    if unchecked_cancelled:
        lines.append(
            f"> **{unchecked_cancelled}** cancelled run(s) were not checked for a job timeout "
            f"(cap {MAX_TIMEOUT_LOOKUPS}). This issue is left open rather than closed as clean."
        )
        lines.append("")
    if not findings:
        lines.append(
            "No workflow executed and failed outside pull requests and merged/closed branches "
            "in this window."
        )
        lines.append("")
        lines.append(
            "Skipped and cancelled runs are deliberately excluded: in this repository they "
            "outnumber real failures by roughly 30:1, and listing them hides the ones that "
            "matter."
        )
    else:
        failing = [f for f in findings if not f.recovered]
        recovered = [f for f in findings if f.recovered]
        lines.extend([f"## Still failing ({len(failing)})", ""])
        lines.extend(_table(failing) if failing else ["Nothing: every row below has recovered."])
        if recovered:
            lines.extend(
                [
                    "",
                    "<details>",
                    f"<summary>Recovered ({len(recovered)}): a later run of the same workflow "
                    "on the same branch succeeded</summary>",
                    "",
                    *_table(recovered),
                    "",
                    "</details>",
                ]
            )
        if tally.unchecked:
            lines.extend(
                [
                    "",
                    f"**{tally.unchecked}** failing run(s) had no step lookup because the "
                    f"{tally.lookup_cap}-lookup cap was reached; they are marked "
                    f"`{UNCHECKED_STEP}`.",
                ]
            )
        if any("startup_failure" in finding.conclusions for finding in findings):
            lines.extend(["", STARTUP_HINT])
    lines.extend(
        [
            "",
            "---",
            "",
            "Maintained by `.github/workflows/workflow-health.yml`, which re-checks daily and "
            "closes this issue when the window is clean.",
        ]
    )
    return "\n".join(lines) + "\n"


def find_issue(repository, *, run_fn=run) -> int | None:
    payload = run_fn(
        [
            "gh",
            "issue",
            "list",
            "--repo",
            repository,
            "--state",
            "open",
            "--search",
            f'"{TITLE}" in:title',
            "--json",
            "number,title",
        ]
    )
    for row in json.loads(payload or "[]"):
        if row.get("title") == TITLE:
            return int(row["number"])
    return None


def publish(repository, body: str, *, has_findings: bool, truncated: bool, run_fn=run) -> str:
    """Keep exactly one issue: open and refreshed while findings exist, closed when clean.

    A truncated window is neither: it must not close the issue, because the part it did not read
    may be the part that failed.
    """
    number = find_issue(repository, run_fn=run_fn)
    if has_findings:
        if number is None:
            run_fn(
                [
                    "gh",
                    "issue",
                    "create",
                    "--repo",
                    repository,
                    "--title",
                    TITLE,
                    "--body",
                    body,
                ]
            )
            return "created"
        run_fn(["gh", "issue", "edit", str(number), "--repo", repository, "--body", body])
        return "updated"
    if truncated:
        return "incomplete"
    if number is None:
        return "none"
    run_fn(["gh", "issue", "close", str(number), "--repo", repository, "--comment", body])
    return "closed"


def check(repository, *, days: int = 7, dry_run: bool = False, run_fn=run, now=None) -> dict:
    """Collect, group and publish. Returns the machine-readable result the workflow records."""
    if not 1 <= days <= MAX_WINDOW_DAYS:
        # A window the walk cannot cover would be reported as clean for the days it never read.
        raise ValueError(f"--days must be between 1 and {MAX_WINDOW_DAYS}; got {days}")
    moment = now or datetime.now(UTC)
    since = moment - timedelta(days=days)
    runs, truncated = fetch_runs(repository, since, moment, run_fn=run_fn)
    timeout_jobs, unchecked_cancelled = find_job_timeouts(repository, runs, run_fn=run_fn)
    closed_branches = fetch_closed_pr_branches(repository, runs, run_fn=run_fn)
    findings, tally = build_findings(
        runs,
        jobs_for=lambda run_id: (
            timeout_jobs.get(run_id) or fetch_jobs(repository, run_id, run_fn=run_fn)
        ),
        closed_branches=closed_branches,
        reason_for=lambda jobs: failure_reason(repository, jobs, run_fn=run_fn),
    )
    body = render(
        findings,
        tally=tally,
        since=since.strftime("%Y-%m-%d"),
        truncated=truncated,
        unchecked_cancelled=unchecked_cancelled,
    )
    action = (
        "dry-run"
        if dry_run
        else publish(
            repository,
            body,
            has_findings=bool(findings),
            truncated=truncated or bool(unchecked_cancelled),
            run_fn=run_fn,
        )
    )
    return {
        "since": since.strftime("%Y-%m-%d"),
        "checked": tally.total,
        "executed_and_failed": tally.failed,
        "succeeded": tally.succeeded,
        "not_executed": tally.not_executed,
        "pending": tally.pending,
        "ignored_closed_pr_failures": tally.ignored,
        "job_lookups_capped": tally.unchecked,
        "cancelled_unchecked": unchecked_cancelled,
        "coverage": "truncated" if truncated else "complete",
        "findings": [
            {
                "workflow": finding.workflow,
                "branch": finding.branch,
                "count": finding.count,
                "commits": finding.commits,
                "steps": dict(sorted(finding.steps.items())),
                "reasons": dict(sorted(finding.reasons.items())),
                "conclusions": dict(sorted(finding.conclusions.items())),
                "latest": finding.latest,
                "recovered": finding.recovered,
            }
            for finding in findings
        ],
        "issue_action": action,
        "body": body,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help=f"Days back to check (1-{MAX_WINDOW_DAYS}).",
    )
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the report without touching the issue.",
    )
    args = parser.parse_args(argv)
    if not args.repository:
        parser.error("--repository (or GITHUB_REPOSITORY) is required")
    result = check(args.repository, days=args.days, dry_run=args.dry_run)
    args.result.parent.mkdir(parents=True, exist_ok=True)
    args.result.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))
    if result["coverage"] == "truncated":
        print(
            "::warning title=Workflow health coverage incomplete::A day exceeded the API's "
            "1,000-result cap, so the issue was not closed as clean.",
            flush=True,
        )
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(result["body"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
