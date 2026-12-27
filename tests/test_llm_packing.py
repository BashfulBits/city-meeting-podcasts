"""The packet outcome record (review/78 §8.1)."""

from __future__ import annotations

import json

from citypods.compute import llm_packing


class _Storage:
    def __init__(self, fail: bool = False):
        self.objects: dict[str, str] = {}
        self.fail = fail

    def put_file(self, key, path, content_type):
        if self.fail:
            raise RuntimeError("bucket down")
        self.objects[key] = path.read_text(encoding="utf-8")


def test_packet_facts_keeps_only_allowlisted_values():
    inputs = {"packet": {"items": 3, "split_depth": None, "prompt": "secret"}}
    assert llm_packing.packet_facts(inputs) == {"items": 3}
    assert llm_packing.packet_facts({}) is None
    assert llm_packing.packet_facts(None) is None


def test_row_is_payload_free_and_tolerates_an_older_worker():
    row = llm_packing.outcome_row(
        recipe_hash="r1",
        job_id="j1",
        result="failed",
        status={"state": "failed", "terminal_diagnostic": {"route_id": "x"}, "payload_key": "p"},
    )
    assert row["busy_ms"] is None and row["items"] is None
    assert "terminal_diagnostic" not in row and "payload_key" not in row


def test_write_rows_writes_one_object_per_call_outside_state():
    storage = _Storage()
    llm_packing.write_rows(storage, [{"job_id": "a"}, {"job_id": "b"}])
    ((key, body),) = storage.objects.items()
    assert key.startswith("llm_packing/") and key.endswith(".jsonl")
    assert [json.loads(line)["job_id"] for line in body.splitlines()] == ["a", "b"]


def test_write_failure_never_raises(capsys):
    llm_packing.write_rows(_Storage(fail=True), [{"job_id": "a"}])
    assert "could not write 1 outcome row" in capsys.readouterr().out


def test_only_a_packet_declared_splittable_is_splittable():
    from citypods.compute.llm_packing import splittable

    assert splittable({"packet": {"items": 2, "splittable": True}}) is True
    assert splittable({"packet": {"items": 2}}) is False
    assert splittable({}) is False


def test_answered_items_counts_distinct_judge_answers():
    from citypods.compute.base import JobResult
    from citypods.compute.llm import _answered_items
    from citypods.judging.backends import JUDGE_REQUEST_CONTRACT, ensure_contract

    ensure_contract()
    content = (
        '{"verdicts": [{"id": "a", "verdict": true, "reason": "r"}],'
        ' "levels": [{"id": "b", "level": 2, "reason": "r"}], "choices": []}'
    )
    result = JobResult(
        task="judge", recipe_hash="r", output={"choices": [{"message": {"content": content}}]}
    )

    assert _answered_items(JUDGE_REQUEST_CONTRACT, result) == 2
    # No contract, an unreadable reply or a failure has no count.
    assert _answered_items(None, result) is None
    assert _answered_items(JUDGE_REQUEST_CONTRACT, ValueError("failed")) is None
    broken = JobResult(task="judge", recipe_hash="r", output={})
    assert _answered_items(JUDGE_REQUEST_CONTRACT, broken) is None
