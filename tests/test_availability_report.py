from __future__ import annotations

import csv
import io
from datetime import UTC, datetime

from citypods.availability_report import (
    build_city_report,
    recording_status,
    render_csv,
    render_markdown,
)

NOW = datetime(2026, 12, 29, tzinfo=UTC)


def _record(day, body="City Council", *, url="https://a/x.m4a", state=None, error=None, **extra):
    return {
        "published": f"{day}T18:00:00+00:00",
        "body": body,
        "title": f"{body} {day}",
        "video_url": "https://v.example/1",
        "audio": {"url": url, "error": error},
        "media_availability": {"state": state} if state else None,
        **extra,
    }


def _row(day, body="City Council", title="Meeting", **extra):
    return {"published": f"{day}T18:00:00+00:00", "body": body, "title": title, **extra}


def test_recording_status_separates_unavailable_from_pending():
    assert recording_status(_record("2026-01-01")) == ("available", "")
    assert recording_status(_record("2026-01-01", state="confirmed_partial"))[0] == "partial"
    # A withheld verdict keeps media out of the feeds even when a file was hosted.
    assert recording_status(_record("2026-01-01", state="missing")) == ("unavailable", "missing")
    failing = _record("2026-01-01", url=None, error="source-http-500")
    assert recording_status(failing) == ("unavailable", "failing: source-http-500")
    assert recording_status(_record("2026-01-01", url=None)) == ("pending", "")


def test_report_counts_a_recording_once_and_keeps_the_better_copy():
    failing = {"u1": _record("2026-01-05", url=None, error="error")}
    hosted = {"u1": _record("2026-01-05")}

    report = build_city_report("austin-tx", [failing, hosted], [], now=NOW)

    assert dict(report.counts()) == {"available": 1}
    assert not report.has_calendar


def test_calendar_rows_without_a_recording_are_no_video():
    episodes = {
        "u1": _record("2026-03-04", "Council Briefing", provider_guid="guid-1"),
        "u2": _record("2026-03-11", "Library Board"),
    }
    calendar = {
        # Linked, but no stored recording matches it.
        "n4": _row("2026-06-03", video_url="https://v.example/3"),
        # Recorded: same day under a shorter name, or linked by the provider's id.
        "c1": _row("2026-03-04", "Briefing"),
        "c2": _row("2026-04-01", "City Council", video_guid="guid-1"),
        # Not meetings, or too recent to judge.
        "c4": _row("2026-03-05", "Public Notices - Proposed Budget"),
        "c5": _row("2026-12-28"),
        # Unrecorded.
        "n1": _row("2026-03-11", "Parks Commission"),
        "n2": _row("2020-01-08", "Library Board"),
        "n3": _row("2026-05-06", title="CANCELLED Meeting"),
    }

    report = build_city_report("demo-tx", [episodes], [calendar], now=NOW)

    listed = {m.uid: m for m in report.meetings if m.uid.startswith(("c", "n"))}
    assert {uid: m.status for uid, m in listed.items()} == {
        "n1": "no_video",
        "n2": "no_video",
        "n3": "cancelled",
        "n4": "pending",
    }
    assert listed["n1"].other_recording_that_day
    assert listed["n2"].predates_recordings and not listed["n1"].predates_recordings


def test_outputs_date_the_missing_meetings_and_disarm_formulas():
    episodes = {
        "u1": _record("2026-01-05"),
        "u2": _record(
            "2026-01-12",
            url=None,
            state="missing",
            title="=HYPERLINK(1)",
            video_url="https://v.example/a.m3u8?token=secret",
        ),
    }
    report = build_city_report("demo-tx", [episodes], [], now=NOW)

    [row] = csv.DictReader(io.StringIO(render_csv([report])))
    assert (row["date"], row["status"], row["reason"]) == ("2026-01-12", "unavailable", "missing")
    assert row["title"] == "'=HYPERLINK(1)"
    assert row["url"] == "https://v.example/a.m3u8"
    markdown = render_markdown([report], now=NOW)
    # No calendar source: the no-video columns are unknown, not zero.
    assert "| demo-tx | 1 | 0 | 1 | - | - | 0 |" in markdown
    # The year and body tables say the same.
    assert "| 2026 | 1 | 0 | 1 | - | - | 0 |" in markdown
    assert "| City Council | 1 | 0 | 1 | - | - | 0 |" in markdown
    assert "### By body" in markdown
    assert "### By body" not in render_markdown([report], now=NOW, by_body=False)
