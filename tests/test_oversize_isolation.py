"""Tests must never write oversize events to the runner's real report (GH#3210)."""

from __future__ import annotations

import os

from citypods.compute.oversize_report import record_oversize, report_path


def test_report_path_is_isolated_from_runner_temp(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path / "runner"))
    assert str(tmp_path / "runner") not in report_path()


def test_test_events_do_not_reach_runner_temp(monkeypatch, tmp_path):
    runner = tmp_path / "runner"
    runner.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner))
    record_oversize(lane="remedy", reason="x", uid="test-source", input_tokens=1, limit=1)
    assert os.listdir(runner) == []
