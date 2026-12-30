"""Packet record retention (review/78 §10.5)."""

from __future__ import annotations

from datetime import date

from citypods.storage import s3
from scripts import llm_packing_prune as prune

TODAY = date(2027, 2, 1)
OLD = "llm_packing/2027-01-01/run-a.jsonl"
EDGE = "llm_packing/2027-01-02/run-b.jsonl"
ODD = [
    "llm_packing/notes.txt",
    "llm_packing/2027-13-01/run.jsonl",
    "llm_packing/2020-01-01/deeper/run.jsonl",
    "state/llm_packing/2020-01-01/run.jsonl",
]


def test_only_records_older_than_thirty_days_expire():
    old, odd = prune.expired([OLD, EDGE, *ODD], TODAY)
    assert old == [OLD] and odd == ODD


class _Storage:
    def __init__(self):
        self.deleted: list[str] = []

    def list_objects(self, prefix=""):
        return [("llm_packing/2020-01-01/x.jsonl", None), ("llm_packing/keep.txt", None)]

    def delete(self, key):
        self.deleted.append(key)


def test_nothing_is_deleted_without_apply(monkeypatch):
    storage = _Storage()
    monkeypatch.setattr(s3, "b2_from_env", lambda: storage)
    assert prune.main([]) == 0 and storage.deleted == []
    assert prune.main(["--apply"]) == 0
    assert storage.deleted == ["llm_packing/2020-01-01/x.jsonl"]
