"""Workflow health: the report must drop non-executed runs and file one deduplicated issue."""

from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from scripts import workflow_health as health


def _run(
    run_id,
    workflow,
    conclusion,
    *,
    created="2026-12-05T05:00:00Z",
    branch="main",
    sha=None,
):
    return {
        "id": run_id,
        "name": workflow,
        "conclusion": conclusion,
        "created_at": created,
        "head_branch": branch,
        "head_sha": sha if sha is not None else f"{run_id:040x}",
        "html_url": f"https://example.test/runs/{run_id}",
    }


def _jobs(*step_names, conclusion="failure"):
    steps = [
        {"name": name, "conclusion": "success" if index else "failure"}
        for index, name in enumerate(step_names)
    ]
    return {"jobs": [{"name": "test", "conclusion": conclusion, "steps": steps}]}


def test_skipped_and_cancelled_runs_are_counted_but_never_reported():
    """The whole point: 166 skipped runs against 5 failures must not look like 171 problems."""
    runs = [
        _run(1, "CI", "skipped"),
        _run(2, "CI", "cancelled"),
        _run(3, "ASR", "neutral"),
        _run(4, "Deploy", "success"),
        _run(5, "ASR", "failure"),
    ]
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert [finding.workflow for finding in findings] == ["ASR"]
    assert (tally.failed, tally.succeeded, tally.not_executed, tally.pending) == (1, 1, 3, 0)
    body = health.render(findings, tally=tally, since="2026-12-01")
    assert "**1** executed and failed" in body
    assert "**1** succeeded" in body
    assert "**3** did not execute" in body
    assert "| CI |" not in body


def test_a_success_is_never_described_as_not_executed():
    """A success ran; calling it 'did not execute' overstates the noise by hundreds of runs."""
    runs = [_run(1, "CI", "success"), _run(2, "CI", "skipped")]
    _findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    body = health.render([], tally=tally, since="2026-12-01")

    assert tally.succeeded == 1
    assert tally.not_executed == 1
    assert "**1** succeeded" in body
    assert "**1** did not execute" in body


def test_a_queued_run_is_pending_not_a_failure():
    runs = [_run(1, "CI", None)]
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert findings == []
    assert tally.pending == 1
    assert tally.failed == 0


def test_findings_group_by_workflow_and_branch_including_each_step():
    runs = [
        _run(1, "CI", "failure"),
        _run(2, "CI", "failure", created="2026-12-06T05:00:00Z"),
        _run(3, "CI", "timed_out"),
        _run(4, "CI", "failure", branch="feat/other"),
    ]
    jobs = {
        1: _jobs("Lint (ruff)"),
        2: _jobs("Lint (ruff)"),
        3: _jobs("Test (pytest)"),
        4: _jobs("Build"),
    }
    findings, _tally = health.build_findings(runs, jobs_for=jobs.__getitem__)

    assert [(f.workflow, f.branch, f.count) for f in findings] == [
        ("CI", "main", 3),
        ("CI", "feat/other", 1),
    ]
    main = findings[0]
    assert main.steps == {"test / Lint (ruff)": 2, "test / Test (pytest)": 1}
    assert main.conclusions == {"failure": 2, "timed_out": 1}
    assert main.commits == 3
    # The newest run is the example, because it is the one most likely to still reproduce.
    assert main.latest == "2026-12-06T05:00:00Z"
    assert main.sample == "https://example.test/runs/2"


def test_startup_failure_skips_the_jobs_lookup_and_carries_the_platform_hint():
    """A startup_failure has no jobs and no log, so looking them up would be a wasted request."""
    looked_up: list[int] = []
    runs = [_run(3999, "Remedy feedback", "startup_failure")]

    findings, tally = health.build_findings(
        runs, jobs_for=lambda run_id: looked_up.append(run_id) or {}
    )

    assert looked_up == []
    assert findings[0].steps == {"-": 1}
    body = health.render(findings, tally=tally, since="2026-12-01")
    assert "`startup_failure` has no jobs and no log" in body
    assert "pull_request_target" in body


def test_jobs_lookups_are_bounded_so_a_bad_window_cannot_flood_the_api():
    runs = [_run(index, "CI", "failure") for index in range(10)]
    calls = 0

    def jobs_for(_run_id):
        nonlocal calls
        calls += 1
        return _jobs("x")

    findings, tally = health.build_findings(runs, jobs_for=jobs_for, max_lookups=3)

    assert calls == 3
    assert tally.unchecked == 7
    assert findings[0].steps[health.UNCHECKED_STEP] == 7
    body = health.render(findings, tally=tally, since="2026-12-01")
    assert "3-lookup cap was reached" in body
    assert health.UNCHECKED_STEP in body


def test_lookup_cap_favors_repeated_workflows_then_newest_runs():
    runs = [
        _run(1, "Common", "failure", created="2026-12-05T01:00:00Z"),
        _run(2, "Common", "failure", created="2026-12-05T02:00:00Z"),
        _run(3, "Rare", "failure", created="2026-12-06T00:00:00Z"),
    ]
    looked: list[int] = []

    def jobs_for(run_id):
        looked.append(run_id)
        return _jobs(f"step {run_id}")

    findings, tally = health.build_findings(runs, jobs_for=jobs_for, max_lookups=2)

    # The repeated workflow is looked up first even though the single failure is newer, and
    # within that workflow the newer run is looked up first.
    assert looked == [2, 1]
    rare = next(finding for finding in findings if finding.workflow == "Rare")
    assert rare.steps == {health.UNCHECKED_STEP: 1}
    assert tally.unchecked == 1


def test_single_page_and_multi_page_payloads_both_parse():
    single = json.dumps({"workflow_runs": [{"id": 1}]})
    multiple = json.dumps([{"workflow_runs": [{"id": 1}]}, {"workflow_runs": [{"id": 2}]}])

    assert health._workflow_runs(single) == [{"id": 1}]
    assert health._workflow_runs(multiple) == [{"id": 1}, {"id": 2}]
    assert health._workflow_runs("") == []


def test_paging_stops_at_the_first_short_page():
    pages = [[{"id": 1}, {"id": 2}], [{"id": 3}]]
    calls: list[str] = []

    def fake_run(args):
        calls.append(args[-1])
        return json.dumps({"workflow_runs": pages[len(calls) - 1]})

    runs, truncated = health.fetch_day("owner/repo", "2026-12-01", run_fn=fake_run, per_page=2)

    assert [run["id"] for run in runs] == [1, 2, 3]
    assert truncated is False
    assert len(calls) == 2


def test_a_busy_day_is_read_again_by_the_hour_and_stays_complete():
    def fake_run(args):
        window = args[-1].split("created=")[1].split("&")[0]
        if "T" not in window:
            return json.dumps({"workflow_runs": [{"id": 0}] * health.PER_PAGE})
        return json.dumps({"workflow_runs": [{"id": window}]})

    runs, truncated = health.fetch_day("owner/repo", "2026-12-01", run_fn=fake_run)

    assert len(runs) == 24
    assert truncated is False


def test_pull_request_check_failures_are_not_filed_but_the_same_check_on_main_is():
    runs = [
        {**_run(1, "CI", "failure", branch="fix/x"), "event": "pull_request"},
        {**_run(2, "CI", "failure"), "event": "push"},
        {
            **_run(3, "R12 merged batch reconciliation", "failure", branch="b"),
            "event": "pull_request",
        },
    ]
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert [(f.workflow, f.branch) for f in findings] == [
        ("CI", "main"),
        ("R12 merged batch reconciliation", "b"),
    ]
    assert tally.ignored == 1


def test_the_window_is_read_one_day_at_a_time():
    """A create-filtered search caps at 1,000 results, so one wide query can silently truncate."""
    days: list[str] = []

    def fake_run(args):
        days.append(args[-1].split("created=")[1].split("&")[0])
        return json.dumps({"workflow_runs": []})

    runs, truncated = health.fetch_runs(
        "owner/repo",
        datetime(2026, 12, 5, tzinfo=UTC),
        datetime(2026, 12, 8, tzinfo=UTC),
        run_fn=fake_run,
    )

    assert days == ["2026-12-05", "2026-12-06", "2026-12-07", "2026-12-08"]
    assert runs == [] and truncated is False


def test_a_day_at_the_result_cap_marks_coverage_incomplete():
    def fake_run(args):
        return json.dumps({"workflow_runs": [{"id": index} for index in range(health.PER_PAGE)]})

    _runs, truncated = health.fetch_day("owner/repo", "2026-12-01", run_fn=fake_run)

    assert truncated is True


def test_an_incomplete_window_never_closes_the_issue():
    """'No failures in the part I looked at' is not 'no failures'."""
    commands: list[list[str]] = []

    def fake_run(args):
        commands.append(args)
        if args[:3] == ["gh", "issue", "list"]:
            return json.dumps([{"number": 7, "title": health.TITLE}])
        return ""

    assert (
        health.publish("owner/repo", "body", has_findings=False, truncated=True, run_fn=fake_run)
        == "incomplete"
    )
    assert [c[2] for c in commands] == ["list"]


def test_one_issue_is_created_then_refreshed_then_closed_when_clean():
    commands: list[list[str]] = []
    existing: list[int] = []

    def fake_run(args):
        commands.append(args)
        if args[:3] == ["gh", "issue", "list"]:
            return json.dumps([{"number": 7, "title": health.TITLE}] if existing else [])
        if args[:3] == ["gh", "issue", "create"]:
            existing.append(7)
        if args[:3] == ["gh", "issue", "close"]:
            existing.clear()
        return ""

    def publish(**kwargs):
        return health.publish("owner/repo", "body", run_fn=fake_run, **kwargs)

    assert publish(has_findings=True, truncated=False) == "created"
    assert publish(has_findings=True, truncated=False) == "updated"
    assert publish(has_findings=False, truncated=False) == "closed"
    assert [c[2] for c in commands] == ["list", "create", "list", "edit", "list", "close"]


def test_clean_window_files_nothing_at_all():
    commands: list[list[str]] = []

    def fake_run(args):
        commands.append(args)
        return "[]"

    action = health.publish(
        "owner/repo", "body", has_findings=False, truncated=False, run_fn=fake_run
    )

    assert action == "none"
    assert [c[2] for c in commands] == ["list"]


def test_check_reports_the_result_the_workflow_records(tmp_path: Path):
    def fake_run(args):
        if "/actions/runs?" in args[-1]:
            # Each day is queried separately, so scope the runs to one of them.
            day = args[-1].split("created=")[1].split("&")[0]
            runs = (
                [_run(1, "ASR", "skipped"), _run(2, "ASR", "failure")]
                if day == "2026-12-05"
                else []
            )
            return json.dumps({"workflow_runs": runs})
        if args[-1].endswith("/jobs"):
            return json.dumps(_jobs("transcribe worker 2/3"))
        if args[:3] == ["gh", "issue", "list"]:
            return "[]"
        return ""

    result = health.check(
        "owner/repo",
        days=3,
        run_fn=fake_run,
        now=datetime(2026, 12, 8, tzinfo=UTC),
    )

    assert result["since"] == "2026-12-05"
    assert (result["checked"], result["executed_and_failed"], result["not_executed"]) == (2, 1, 1)
    assert result["coverage"] == "complete"
    assert result["findings"][0]["steps"] == {"test / transcribe worker 2/3": 1}
    assert result["ignored_closed_pr_failures"] == 0
    assert result["job_lookups_capped"] == 0
    assert result["issue_action"] == "created"
    assert health.MARKER in result["body"]


def test_an_older_failure_is_found_even_when_a_newer_day_is_full():
    """The window is read one day per query, so one busy day cannot hide an earlier failure."""

    def fake_run(args):
        day = args[-1].split("created=")[1].split("&")[0]
        page = args[-1].split("page=")[1]
        if day == "2026-12-07":
            if page != "1":
                return json.dumps({"workflow_runs": []})
            return json.dumps({"workflow_runs": [_run(i, "CI", "skipped") for i in range(100)]})
        if day == "2026-12-04":
            return json.dumps({"workflow_runs": [_run(999, "ASR", "failure")]})
        return json.dumps({"workflow_runs": []})

    runs, truncated = health.fetch_runs(
        "owner/repo",
        datetime(2026, 12, 4, tzinfo=UTC),
        datetime(2026, 12, 7, tzinfo=UTC),
        run_fn=fake_run,
    )
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert truncated is False
    assert tally.failed == 1
    assert [finding.workflow for finding in findings] == ["ASR"]


def test_an_impossible_window_is_rejected_instead_of_reported_clean():
    """A window the walk cannot cover must never publish a clean result."""
    for days in (0, -1, health.MAX_WINDOW_DAYS + 1):
        try:
            health.check("owner/repo", days=days, run_fn=lambda _args: "[]")
        except ValueError as exc:
            assert "--days" in str(exc)
        else:  # pragma: no cover - the assertion below is the failure
            raise AssertionError(f"days={days} should be rejected")


def test_run_text_is_escaped_before_it_reaches_the_public_table():
    """Branch and step names can be attacker-influenced on fork pull requests."""
    runs = [_run(1, "CI|evil", "failure", branch="fork/@someone|x")]
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("step @here"))

    body = health.render(findings, tally=tally, since="2026-12-01")

    assert "CI|evil" not in body
    assert "@someone" not in body
    assert "@here" not in body
    assert "&#64;" in body


def test_merged_or_closed_pull_request_branch_failures_are_counted_but_excluded():
    runs = [
        _run(1, "CI", "failure", branch="fix/already-merged"),
        _run(2, "CI", "failure", branch="main"),
    ]
    findings, tally = health.build_findings(
        runs,
        jobs_for=lambda _id: _jobs("x"),
        closed_branches={"fix/already-merged"},
    )

    assert [finding.branch for finding in findings] == ["main"]
    assert tally.failed == 2
    assert tally.ignored == 1
    body = health.render(findings, tally=tally, since="2026-12-01")
    assert "**1** on pull requests or finished branches, excluded" in body


def test_closed_pr_branch_lookup_ignores_merged_branches_but_keeps_open_ones():
    runs = [
        _run(1, "CI", "failure", branch="fix/merged"),
        _run(2, "CI", "failure", branch="fix/open"),
        _run(3, "CI", "failure", branch="main"),
    ]
    states = {
        "fix/merged": [{"state": "MERGED"}],
        "fix/open": [{"state": "OPEN"}],
    }
    calls: list[str] = []

    def fake_run(args):
        branch = args[args.index("--head") + 1]
        calls.append(branch)
        return json.dumps(states[branch])

    closed = health.fetch_closed_pr_branches("owner/repo", runs, run_fn=fake_run)

    assert closed == {"fix/merged"}
    assert calls == ["fix/merged", "fix/open"]


def test_a_finding_is_marked_recovered_after_a_later_success_on_the_same_branch():
    runs = [
        _run(1, "ASR", "failure", created="2026-12-05T00:00:00Z"),
        _run(2, "ASR", "success", created="2026-12-06T00:00:00Z"),
    ]
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert findings[0].recovered is True
    body = health.render(findings, tally=tally, since="2026-12-01")
    assert "## Still failing (0)" in body
    assert body.index("<summary>Recovered (1)") < body.index("| ASR |")


def test_a_renamed_workflow_is_one_row_under_its_new_name_and_can_recover():
    path = ".github/workflows/r7.yml"
    runs = [
        _run(1, "R7 Diarization", "failure", created="2026-12-05T00:00:00Z"),
        _run(2, "ASR: diarization", "failure", created="2026-12-06T00:00:00Z"),
        _run(3, "ASR: diarization", "success", created="2026-12-07T00:00:00Z"),
    ]
    findings, _tally = health.build_findings(
        [{**item, "path": path} for item in runs], jobs_for=lambda _id: _jobs("x")
    )

    assert [(f.workflow, f.count, f.ran, f.recovered) for f in findings] == [
        ("ASR: diarization", 2, 3, True)
    ]


def test_a_deleted_branch_without_a_pull_request_is_excluded_but_a_live_one_is_not():
    runs = [
        _run(1, "Debug", "failure", branch="diag/gone"),
        _run(2, "Debug", "failure", branch="diag/live"),
        {
            **_run(3, "Debug", "failure", branch="patch-1"),
            "head_repository": {"full_name": "someone/fork"},
        },
    ]

    def fake_run(args):
        if args[:3] == ["gh", "pr", "list"]:
            return "[]"
        # The API matches by prefix, so a longer branch name must not count.
        ref = args[-1].split("matching-refs/")[1]
        refs = {"heads/diag/gone": "refs/heads/diag/gone-2", "heads/diag/live": "refs/" + ref}
        return json.dumps([{"ref": refs[ref]}])

    closed = health.fetch_closed_pr_branches("owner/repo", runs, run_fn=fake_run)

    assert closed == {"diag/gone"}


def test_a_success_on_another_branch_does_not_mark_a_finding_recovered():
    runs = [
        _run(1, "ASR", "failure", branch="feat/x", created="2026-12-05T00:00:00Z"),
        _run(2, "ASR", "success", branch="main", created="2026-12-06T00:00:00Z"),
    ]
    findings, _tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert findings[0].recovered is False


def test_a_finding_shows_how_many_of_the_runs_that_executed_failed():
    runs = [
        _run(1, "R7", "failure", created="2026-12-05T00:00:00Z"),
        _run(2, "R7", "success", created="2026-12-06T00:00:00Z"),
        _run(3, "R7", "failure", created="2026-12-07T00:00:00Z"),
        _run(4, "R7", "cancelled", created="2026-12-08T00:00:00Z"),
    ]
    findings, tally = health.build_findings(runs, jobs_for=lambda _id: _jobs("x"))

    assert (findings[0].count, findings[0].ran) == (2, 3)
    assert "| 2/3 (2) |" in health.render(findings, tally=tally, since="2026-12-01")


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (
            ["The hosted runner lost communication with the server. Anything"],
            "runner lost (often out of memory or disk)",
        ),
        (["Process completed with exit code 1.", "disk is full"], "disk is full"),
        (["Process completed with exit code 1."], ""),
        (["Process completed with exit code 143."], "Process completed with exit code 143"),
        (["The action 'Audio' has timed out after 330 minutes."], "timed out"),
        ([], ""),
    ],
)
def test_a_failure_reason_comes_from_the_failed_jobs_annotations(messages, expected):
    payload = json.dumps([{"annotation_level": "failure", "message": m} for m in messages])
    jobs = {"jobs": [{"id": 7, "conclusion": "failure", "name": "x"}]}

    assert health.failure_reason("o/r", jobs, run_fn=lambda _args: payload) == expected


def test_an_annotation_lookup_that_fails_costs_only_the_reason():
    def fail(_args):
        raise subprocess.CalledProcessError(1, "gh")

    jobs = {"jobs": [{"id": 7, "conclusion": "failure"}]}

    assert health.failure_reason("o/r", jobs, run_fn=fail) == ""


def test_a_warning_annotation_is_not_a_failure_reason():
    payload = json.dumps([{"annotation_level": "warning", "message": "has timed out after"}])
    jobs = {"jobs": [{"id": 7, "conclusion": "failure"}]}

    assert health.failure_reason("o/r", jobs, run_fn=lambda _args: payload) == ""


def test_a_cancelled_run_that_hit_its_job_timeout_is_reported_as_timed_out():
    jobs = {
        "jobs": [
            {
                "id": 7,
                "name": "budget",
                "conclusion": "cancelled",
                "steps": [{"name": "Build report", "conclusion": "cancelled"}],
            }
        ]
    }
    notes = [
        {
            "annotation_level": "failure",
            "message": "The job has exceeded the maximum execution time of 10m0s",
        }
    ]

    def run_fn(args):
        return json.dumps(notes if "/annotations" in args[2] else jobs)

    runs = [
        {
            "id": 1,
            "conclusion": "cancelled",
            "event": "schedule",
            "run_started_at": "2026-12-31T14:00:00Z",
            "updated_at": "2026-12-31T14:11:00Z",
        }
    ]
    found, unchecked = health.find_job_timeouts("o/r", runs, run_fn=run_fn)

    assert runs[0]["conclusion"] == "timed_out"
    assert unchecked == 0
    assert health.failing_step(found[1]) == "budget / Build report"
    assert health.failure_reason("o/r", found[1], run_fn=run_fn) == "timed out"


def test_superseded_short_and_pull_request_cancellations_stay_cancelled():
    def run_fn(args):
        if "/annotations" in args[2]:
            return json.dumps([{"annotation_level": "failure", "message": "Canceled"}])
        return json.dumps(
            {"jobs": [{"id": 7, "conclusion": "cancelled", "steps": [{"name": "x"}]}]}
        )

    base = {"conclusion": "cancelled", "run_started_at": "2026-12-31T14:00:00Z"}
    runs = [
        {**base, "id": 1, "event": "push", "updated_at": "2026-12-31T14:30:00Z"},
        {**base, "id": 2, "event": "push", "updated_at": "2026-12-31T14:00:30Z"},
        {**base, "id": 3, "event": "pull_request", "updated_at": "2026-12-31T14:30:00Z"},
    ]
    found, _unchecked = health.find_job_timeouts("o/r", runs, run_fn=run_fn)

    assert found == {}
    assert [item["conclusion"] for item in runs] == ["cancelled"] * 3


def test_timeout_lookups_are_capped_and_the_rest_counted():
    runs = [
        {"id": i, "conclusion": "cancelled", "event": "schedule", "updated_at": ""}
        for i in range(3)
    ]
    _found, unchecked = health.find_job_timeouts(
        "o/r", runs, run_fn=lambda _args: "{}", max_lookups=1
    )

    assert unchecked == 2
