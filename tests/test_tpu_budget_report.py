"""The TPU budget report's arithmetic (review/80 §7)."""

from datetime import UTC, datetime, timedelta

import pytest

from citypods.compute.tpu_runs import TpuRun
from scripts.compute import tpu_budget_report as report


def _item(work_class, hours, state="queued"):
    return {"work_class": work_class, "state": state, "duration_hours": hours}


def test_only_queued_work_counts_and_unknown_lengths_count_as_average():
    work = report.remaining_work(
        [
            _item("transcript-asr", 2.0),
            _item("transcript-asr", 4.0),
            _item("transcript-asr", None),
            _item("transcript-asr", 50.0, state="done"),
            {**_item("transcript-asr", 7.0, state="done"), "refresh": True},
            _item("agenda-text", 9.0),
        ]
    )
    assert set(work) == {"transcript-asr", report.REFRESH}
    assert work[report.REFRESH]["recordings"] == 1
    row = work["transcript-asr"]
    assert (row["recordings"], row["audio_hours"]) == (3, 9.0)
    dollars = 9.0 / report.ASR_SPEED * report.OVERHEAD * report.VM_DOLLARS_PER_HOUR
    assert row["dollars"] == pytest.approx(dollars, abs=0.01)


def test_vm_hours_count_from_the_credit_reading_and_skip_failed_creations():
    start = datetime(2026, 12, 24, tzinfo=UTC)

    def run(run_id, begin, end, reason=None):
        return TpuRun(
            run_id=run_id,
            vm_name="vm",
            zone="z",
            sha="s",
            created_at=(start + timedelta(hours=begin)).isoformat(),
            ended_at=None if end is None else (start + timedelta(hours=end)).isoformat(),
            end_reason=reason,
        )

    runs = {
        "before": run("before", -5, -1, "lost"),
        "across": run("across", -2, 3, "lost"),
        "failed": run("failed", 1, 9, "create-failed"),
        "running": run("running", 8, None),
    }
    assert report.vm_hours_since(runs, start, start + timedelta(hours=10)) == pytest.approx(5.0)


def test_uploads_before_the_start_are_left_out():
    def point(hour, gib):
        return {
            "interval": {"startTime": f"2026-12-31T{hour:02d}:00:00Z"},
            "value": {"int64Value": str(gib * 2**30)},
        }

    series = [{"points": [point(9, 2), point(8, 1), point(7, 90)]}]
    assert report.gib_from(series, datetime(2026, 12, 31, 8, tzinfo=UTC)) == 3.0


def test_each_month_has_its_own_free_standard_allowance():
    start = datetime(2026, 12, 31, 8, tzinfo=UTC)
    spans = []

    def sent(begin, end):
        spans.append((begin, end))
        return 150.0 if len(spans) == 1 else 300.0

    gib, dollars = report.standard_dollars(start, datetime(2027, 1, 3, tzinfo=UTC), sent)
    assert spans[0][1] == datetime(2027, 1, 1, 8, tzinfo=UTC)  # midnight Pacific
    assert (gib, dollars) == (450.0, pytest.approx(100 * report.STANDARD_DOLLARS_PER_GIB))
