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


def test_answered_items_counts_only_ids_that_were_asked():
    from citypods.compute.base import JobResult
    from citypods.compute.llm import _answered_items
    from citypods.judging.backends import JUDGE_REQUEST_CONTRACT, ensure_contract

    ensure_contract()
    # Three items asked. "q9" and the made-up id were not.
    content = (
        '{"checks": [{"id": "q1", "verdict": true, "reason": "r"},'
        ' {"id": "q9", "verdict": true, "reason": "r"}],'
        ' "grades": [{"id": "q2", "level": 2, "reason": "r"},'
        ' {"id": "other", "level": 1, "reason": "r"}], "picks": []}'
    )
    result = JobResult(
        task="judge", recipe_hash="r", output={"choices": [{"message": {"content": content}}]}
    )

    assert _answered_items(JUDGE_REQUEST_CONTRACT, result, 3) == 2
    # No numbered contract, no packet size, an unreadable reply or a failure has no count.
    assert _answered_items(None, result, 3) is None
    assert _answered_items("judge-answers-v4", result, 3) is None
    assert _answered_items(JUDGE_REQUEST_CONTRACT, result, None) is None
    assert _answered_items(JUDGE_REQUEST_CONTRACT, ValueError("failed"), 3) is None
    broken = JobResult(task="judge", recipe_hash="r", output={})
    assert _answered_items(JUDGE_REQUEST_CONTRACT, broken, 3) is None


def test_valid_items_writes_one_row_per_recipe_and_starts_over():
    storage = _Storage()
    valid = llm_packing.ValidItems()
    valid.add("r1", "q1", 1)
    valid.add("r1", "q2", 0)
    valid.add("r1", "q1", 0)  # a second marker of one item does not take its answer back
    valid.add("r2", "uid", 3, abstained=2)
    valid.add("", "q3", 1)
    rows = {row["recipe_hash"]: row for row in valid.rows()}
    assert rows["r1"]["kind"] == "valid"
    assert rows["r1"]["parts"] == {"q1": 1, "q2": 0}
    assert rows["r2"]["parts"] == {"uid": 3}
    assert rows["r2"]["abstained"] == {"uid": 2}
    valid.write(storage)
    assert len(storage.objects) == 1
    assert valid.rows() == []


def test_valid_items_survives_a_failed_write():
    valid = llm_packing.ValidItems()
    valid.add("r1", "q1", 1)
    valid.write(_Storage(fail=True))
