#!/usr/bin/env python3
"""Turn a window of Actions runs into one deduplicated, actionable health issue.

The Actions run list is dominated by runs that never executed. Across four days in December 2026
this repository recorded 166 ``skipped`` runs against 5 real failures, plus 20 zero-job
``startup_failure`` runs -- GitHub refused to start the workflow, so there is no job and no log --
all from one platform change. That mix buries the handful of runs that actually need a person.

This reads the same data and reports only the runs that executed and did not succeed, grouped by
(workflow, outcome, failing step), so one regression is one row and one open issue. Everything
else is counted by outcome, never filed.

Two constraints shape the fetching. A create-filtered search returns at most 1,000 results, so one
wide query per window can silently truncate and report a clean result for data it never saw; the
window is therefore read one day at a time, and a day that hits the cap marks coverage incomplete
rather than guessing. And an incomplete window never closes the issue, because "no failures in the
part I looked at" is not "no failures".

Every subprocess goes through an injected ``run_fn``, so grouping and rendering are testable
offline.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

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

# A create-filtered search is capped at 1,000 results, so one day is read at a time. A day that
# reaches the cap is reported as incomplete instead of silently dropped. `MAX_DAYS` is one day of
# headroom over `MAX_WINDOW_DAYS` because the window includes both endpoints.
RESULT_CAP = 1_000
PER_PAGE = 100
MAX_WINDOW_DAYS = 30
MAX_DAYS = MAX_WINDOW_DAYS + 2

# Only failures pay for a jobs lookup (one API call each). A week's distinct failures are few; a
# window that is somehow all failures must not turn into hundreds of requests.
MAX_JOB_LOOKUPS = 40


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
    """One day's runs and whether the API's 1,000-result cap cut that day short."""
    runs: list[dict] = []
    query = f"created={day}&per_page={per_page}"
    for page in range(1, RESULT_CAP // per_page + 1):
        batch = _workflow_runs(
            run_fn(["gh", "api", f"repos/{repository}/actions/runs?{query}&page={page}"])
        )
        runs.extend(batch)
        if len(batch) < per_page:
            break
    return runs, len(runs) >= RESULT_CAP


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
    """One distinct place a workflow executed and failed."""

    workflow: str
    conclusion: str
    step: str = "-"
    count: int = 0
    latest: str = ""
    sample: str = ""
    branch: str = "-"


@dataclass
class Tally:
    """Every run examined, by outcome. Only ``failed`` produces a finding."""

    failed: int = 0
    succeeded: int = 0
    not_executed: int = 0
    pending: int = 0

    @property
    def total(self) -> int:
        return self.failed + self.succeeded + self.not_executed + self.pending


def build_findings(runs, *, jobs_for, max_lookups: int = MAX_JOB_LOOKUPS):
    """Group reported runs by (workflow, outcome, failing step); count everything else."""
    found: dict[tuple[str, str, str], Finding] = {}
    tally = Tally()
    for item in runs:
        conclusion = item.get("conclusion")
        if conclusion in REPORTED:
            tally.failed += 1
        elif conclusion == "success":
            tally.succeeded += 1
        elif conclusion in NOT_EXECUTED:
            tally.not_executed += 1
        else:
            # ``None`` is a run that is queued or still in progress.
            tally.pending += 1
            continue
        if conclusion not in REPORTED:
            continue
        step = "-"
        if conclusion != "startup_failure" and max_lookups > 0:
            max_lookups -= 1
            step = failing_step(jobs_for(item.get("id")))
        workflow = item.get("name") or item.get("path") or "unknown"
        key = (workflow, conclusion, step)
        created = str(item.get("created_at") or "")
        current = found.get(key)
        if current is None:
            found[key] = Finding(
                workflow=workflow,
                conclusion=str(conclusion),
                step=step,
                count=1,
                latest=created,
                sample=str(item.get("html_url") or ""),
                branch=str(item.get("head_branch") or "-"),
            )
            continue
        current.count += 1
        # Keep the newest run as the example: it is the one most likely to still reproduce.
        if created > current.latest:
            current.latest = created
            current.sample = str(item.get("html_url") or current.sample)
            current.branch = str(item.get("head_branch") or current.branch)
    return (
        sorted(found.values(), key=lambda f: (-f.count, f.workflow, f.step)),
        tally,
    )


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


def _link(branch, sample) -> str:
    """Only a real https URL from the API is linked; anything else stays inert text."""
    label = _cell(branch)
    url = str(sample or "")
    if url.startswith("https://"):
        return f"[{label}]({url})"
    return label


def render(findings, *, tally: Tally, since: str, truncated: bool = False) -> str:
    """The issue body. Says what it dropped as a count, so absence is not mistaken for silence."""
    lines = [MARKER, f"# {TITLE}", ""]
    lines.append(
        f"Runs created since `{since}`: **{tally.total}** total -- **{tally.failed}** executed and "
        f"failed, **{tally.succeeded}** succeeded, **{tally.not_executed}** did not execute "
        f"(skipped/cancelled/neutral), **{tally.pending}** still pending."
    )
    lines.append("")
    if truncated:
        lines.append(
            "> **Coverage is incomplete.** At least one day hit the API's 1,000-result cap, so "
            "this is not the whole window. This issue is left open rather than closed as clean."
        )
        lines.append("")
    if not findings:
        lines.append("No workflow executed and failed in this window.")
        lines.append("")
        lines.append(
            "Skipped and cancelled runs are deliberately excluded: in this repository they "
            "outnumber real failures by roughly 30:1, and listing them hides the ones that "
            "matter."
        )
    else:
        lines.append("| Workflow | Outcome | Failing step | Runs | Latest (UTC) | Example |")
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for finding in findings:
            latest = _cell(finding.latest.replace("T", " ").replace("Z", ""))
            example = _link(finding.branch, finding.sample)
            lines.append(
                f"| {_cell(finding.workflow)} | `{_cell(finding.conclusion)}` | "
                f"{_cell(finding.step)} | {finding.count} | {latest} | {example} |"
            )
        if any(finding.conclusion == "startup_failure" for finding in findings):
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
    findings, tally = build_findings(
        runs, jobs_for=lambda run_id: fetch_jobs(repository, run_id, run_fn=run_fn)
    )
    body = render(
        findings,
        tally=tally,
        since=since.strftime("%Y-%m-%d"),
        truncated=truncated,
    )
    action = (
        "dry-run"
        if dry_run
        else publish(
            repository,
            body,
            has_findings=bool(findings),
            truncated=truncated,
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
        "coverage": "truncated" if truncated else "complete",
        "findings": [
            {
                "workflow": finding.workflow,
                "conclusion": finding.conclusion,
                "step": finding.step,
                "count": finding.count,
                "latest": finding.latest,
                "branch": finding.branch,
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
