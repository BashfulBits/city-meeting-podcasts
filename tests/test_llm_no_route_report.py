"""The daily report of queued jobs that no route would take."""

import pytest

from scripts.llm_no_route_report import build_report


def test_report_lists_each_group_with_route_reasons():
    body, found = build_report(
        {
            "now": 7_200_000,
            "queued_scanned": 10,
            "groups": [
                {
                    "purpose": "judge:sibling",
                    "models": ["qwen/qwen3.8-27b"],
                    "jobs": 4,
                    "oldest_created_at": 0,
                    "sample_job_ids": ["a"],
                    "reasons": {"groq_qwen": "reservation_over_burst"},
                }
            ],
        }
    )
    assert found
    assert "4 of 10 queued jobs" in body
    assert "`judge:sibling`: 4 jobs, oldest 2.0 h" in body
    assert "| `groq_qwen` | `reservation_over_burst` |" in body


def test_no_groups_means_no_findings():
    _, found = build_report({"now": 0, "queued_scanned": 3, "groups": []})
    assert not found


def test_ordinary_stats_from_an_older_worker_fail_instead_of_reporting_none():
    with pytest.raises(KeyError):
        build_report({"jobs": {"by_state": {}}})
