"""The packed-work report (review/78 §10.4)."""

from __future__ import annotations

import json
from datetime import date

from citypods.compute.llm_packing import ValidItems
from scripts import llm_budget_monitor
from scripts import llm_packing_report as report_module

DAY = date(2026, 12, 28)


def _jobs(
    n,
    *,
    lane="judge:sibling",
    route="a",
    items=10,
    valid=10,
    result="completed",
    prefix="",
    **extra,
):
    rows = []
    for index in range(n):
        name = f"{prefix}{lane}-{route}-{result}-{index}"
        rows.append(
            {
                "at": f"{DAY}T10:00:00+00:00",
                "job_id": name,
                "recipe_hash": name,
                "purpose": lane,
                "route_id": route,
                "items": items,
                "answered_items": valid if result == "completed" else None,
                "result": result,
                "attempts": 1,
                **extra,
            }
        )
    return rows


def _counted(rows):
    """``rows`` with the valid rows a producer would write from each job's ``answered_items``."""
    valid = ValidItems()
    for row in rows:
        if row.get("answered_items") is not None:
            valid.add(row["recipe_hash"], "all", row["answered_items"])
    return rows + valid.rows()


def _build(rows, **kwargs):
    return report_module.build_report(_counted(rows), DAY, 7, **kwargs)


def _findings(rows, section=None, **kwargs):
    built = _build(rows, **kwargs)
    return [f for f in built["findings"] if section in (None, f["section"])]


def test_one_weak_route_is_route_health():
    rows = _jobs(20, route="a") + _jobs(20, route="b", valid=4)
    [finding] = _findings(rows)
    assert finding["section"] == "route" and finding["route"] == "b"
    assert finding["items_lost"] == 120


def test_the_same_loss_on_every_route_is_our_own_flow():
    rows = _jobs(20, route="a", valid=7) + _jobs(20, route="b", valid=7)
    [finding] = _findings(rows)
    assert finding["section"] == "flow" and finding["items_lost"] == 120


def test_one_route_or_too_few_jobs_cannot_be_told_apart():
    [single] = _findings(_jobs(30, valid=7))
    assert single["section"] == "unknown" and "one route" in single["detail"]
    [small] = _findings(_jobs(30, valid=7) + _jobs(5, route="b", valid=7))
    assert small["section"] == "unknown" and "under 20 jobs" in small["detail"]


def test_routes_are_compared_only_at_the_same_size():
    rows = _jobs(20, route="a", items=4, valid=4) + _jobs(20, route="b", items=40, valid=20)
    assert [f["section"] for f in _findings(rows) if f["items_lost"]] == ["unknown"]


def test_timeouts_and_stats_refusals_are_route_health():
    rows = _jobs(20, route="a") + _jobs(20, route="b", response_timeout_routes=["b"])
    [finding] = _findings(rows)
    assert finding["section"] == "route" and finding["route"] == "b"
    failures = [
        {"route_id": "a", "failure_class": "own_tpm", "count": 25},
        {"route_id": "a", "failure_class": "own_tpm", "count": 1},
        {"route_id": "a", "failure_class": "structured_output_invalid", "count": 50},
    ]
    [refusal] = _findings(_jobs(3), failures=failures, routes={"a": {"model": "m"}})
    assert refusal["section"] == "route" and "`own_tpm` 25 times" in refusal["detail"]


def test_attempts_oversize_and_small_packets_are_flow():
    rows = _jobs(5, items=50, valid=50) + _jobs(
        25, items=2, valid=2, prefix="small", attempts=2, size_excluded_routes=["a"]
    )
    details = " / ".join(f["detail"] for f in _findings(rows, "flow"))
    assert "too large" in details and "attempts per completed" in details
    assert "half the packets hold 2" in details


def test_valid_rows_win_over_answered_and_are_unioned_across_passes():
    rows = _jobs(1, valid=10) + _jobs(1, lane="chapter-titles", items=5)
    first = ValidItems()
    first.add("judge:sibling-a-completed-0", "q1", 1)
    second = ValidItems()
    second.add("judge:sibling-a-completed-0", "q2", 1)
    second.add("judge:sibling-a-completed-0", "q1", 1)
    rows += first.rows() + second.rows()
    jobs = {job["lane"]: job for job in report_module.jobs_from_rows(rows + rows)}
    assert jobs["judge:sibling"]["valid"] == 2
    assert jobs["chapter-titles"]["valid"] is None  # counted lane, nothing recorded


def test_single_item_tag_and_failed_jobs():
    rows = (
        _jobs(1, lane="r6-moments", items=None, valid=None)
        + _jobs(1, lane="topic-tags:tagger", items=8, valid=None)
        + _jobs(1, lane="chapter-locator", result="invalid")
    )
    jobs = {job["lane"]: job["valid"] for job in report_module.jobs_from_rows(rows)}
    assert jobs == {"r6-moments": 1, "topic-tags:tagger": 8, "chapter-locator": 0}


def test_an_empty_day_lists_every_lane_and_renders():
    built = report_module.build_report([], DAY, 7, lanes=["judge:anchor"])
    assert built["findings"] == [] and built["lanes"][0]["jobs"] == 0
    text = report_module.render(built)
    assert "`judge:anchor`" in text and "- None." in text


class _Storage:
    def __init__(self, objects):
        self.objects = objects

    def list_objects(self, prefix=""):
        return [(key, None) for key in self.objects if key.startswith(prefix)]

    def get_file(self, key, path):
        path.write_text(self.objects[key], encoding="utf-8")


def test_collect_reads_only_the_days_asked_for_and_the_section_names_both_lists():
    line = "".join(json.dumps(row) + "\n" for row in _counted(_jobs(30, route="a", valid=7)))
    storage = _Storage(
        {
            f"llm_packing/{DAY}/x.jsonl": line,
            "llm_packing/2026-01-01/old.jsonl": "not json",
        }
    )
    built = report_module.collect(DAY, 7, storage, [])
    assert sum(row["jobs"] for row in built["lanes"]) == 30
    section = report_module.summary_section(built)
    assert "Route health" in section and "our code" in section


def test_the_budget_report_survives_a_record_it_cannot_read(monkeypatch):
    from citypods.storage import s3

    monkeypatch.setattr(s3, "b2_from_env", lambda: None)
    assert "no storage credentials" in llm_budget_monitor.packing_section(str(DAY), [])[0]

    class _Broken:
        def list_objects(self, prefix=""):
            raise OSError("down")

    monkeypatch.setattr(s3, "b2_from_env", _Broken)
    text, count = llm_budget_monitor.packing_section(str(DAY), [])
    assert "OSError" in text and count is None


def test_a_lane_with_no_counts_yet_reports_no_total_loss():
    rows = _jobs(40, lane="judge:anchor", valid=None) + _jobs(
        2, lane="judge:anchor", result="failed"
    )
    built = report_module.build_report(rows, DAY, 7)
    assert built["findings"] == []
    [row] = built["lanes"]
    assert row["valid_items"] is None and row["valid_per_attempt"] is None


def test_the_period_average_counts_only_days_the_lane_ran_and_was_counted():
    [row] = _build(_jobs(2))["lanes"]
    assert row["valid_items_per_day_period"] == 20


def test_a_gap_of_exactly_twenty_points_is_a_route_finding():
    rows = _jobs(20, route="a", valid=7) + _jobs(20, route="b", valid=5)
    assert [f["route"] for f in _findings(rows, "route")] == ["b"]


def test_loss_on_a_route_too_small_to_compare_is_not_called_shared():
    rows = _jobs(20, route="a") + _jobs(20, route="b") + _jobs(10, route="c", valid=0)
    [finding] = _findings(rows)
    assert finding["section"] == "unknown" and finding["items_lost"] == 100


def test_timeouts_count_when_every_job_ended_on_another_route():
    rows = _jobs(20, route="a", response_timeout_routes=["b"])
    [finding] = _findings(rows)
    assert finding["route"] == "b"


def test_answered_alone_is_not_valid_and_abstentions_are_shown():
    [job] = report_module.jobs_from_rows(_jobs(1))
    assert job["valid"] is None
    rows = _jobs(1, lane="chapter-titles", items=5)
    valid = ValidItems()
    valid.add(rows[0]["recipe_hash"], "uid", 3, abstained=2)
    text = report_module.render(report_module.build_report(rows + valid.rows(), DAY, 7))
    assert "`chapter-titles` 2" in text and "By route and size" in text


def test_an_unread_record_leaves_the_budget_issue_alone(tmp_path, monkeypatch):
    from citypods.storage import s3

    monkeypatch.setattr(s3, "b2_from_env", lambda: None)
    stats = tmp_path / "stats.json"
    stats.write_text("{}")
    llm_budget_monitor.main(["--stats-json", str(stats), "--out", str(tmp_path)])
    assert (tmp_path / "has_findings").read_text() == "unknown"


def test_size_arms_are_compared_over_the_period():
    rows = _jobs(3, rung="small", items=18, valid=18) + _jobs(
        3, rung="large", items=35, valid=30, prefix="x"
    )
    built = _build(rows)
    assert {(a["arm"], a["items_per_packet"]) for a in built["arms"]} == {
        ("small", 18),
        ("large", 35),
    }
    assert "## Size arms" in report_module.render(built)
