"""A request too large to submit files one warning issue, once."""

import json
from types import SimpleNamespace

from citypods.compute.base import InferenceJob
from citypods.compute.llm import _report_unadmissible_block
from citypods.compute.oversize_report import record_oversize
from scripts.oversize_issue import distinct_events, report


class FakeGh:
    def __init__(self, existing=()):
        self.existing, self.calls = list(existing), []

    def __call__(self, args):
        self.calls.append(list(args))
        return json.dumps(self.existing) if args[1] == "list" else ""


def test_a_recorded_request_files_one_issue_with_its_sizes(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    for _ in range(2):
        record_oversize(
            lane="chapter-locator", reason="over_input_cap", uid="@u1", input_tokens=9, limit=5
        )
    events = distinct_events([*path.read_text().splitlines(), "not json"])
    gh = FakeGh()
    report(events, "https://run", gh)
    assert [call[1] for call in gh.calls] == ["list", "create"]
    body = gh.calls[1][-1]
    assert "| 9 |" in body and "| 5 |" in body and "@u1" not in body


def test_an_already_filed_request_is_not_filed_again():
    events = distinct_events([json.dumps({"lane": "judge", "uid": "u", "reason": "r"})])
    gh = FakeGh([{"number": 1}])
    report(events, "https://run", gh)
    assert [call[1] for call in gh.calls] == ["list"]


def test_a_flood_is_capped():
    lines = [json.dumps({"lane": "l", "uid": str(i), "reason": "r"}) for i in range(25)]
    gh = FakeGh()
    report(distinct_events(lines), "https://run", gh)
    assert sum(call[1] == "create" for call in gh.calls) == 10


def test_a_worker_refused_recipe_is_reported_with_its_uid_and_limits(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    job = InferenceJob(
        task="agenda-chapter-locate",
        recipe_hash="r1",
        inputs={
            "messages": [{"role": "user", "content": "x" * 4000}],
            "_llm_work": SimpleNamespace(identity="uid-1"),
        },
    )
    _report_unadmissible_block(job, {"terminal_reason": "something_else"})
    assert not path.exists()
    _report_unadmissible_block(job, {"terminal_reason": "unadmissible"})
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["uid"] == "uid-1" and event["reason"] == "refused_by_worker"
    assert event["input_tokens"] >= 1000


def test_the_warning_cannot_carry_a_second_workflow_command(capsys, monkeypatch):
    monkeypatch.delenv("RUNNER_TEMP", raising=False)
    monkeypatch.delenv("CITYPODS_OVERSIZE_REPORT", raising=False)
    record_oversize(lane="l", reason="r", uid="u\n::error::boom")
    assert capsys.readouterr().out.count("\n") == 1
