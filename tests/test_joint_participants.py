"""Joint-participant ledger schema/validator (review/63 §2.2, §6.6); synthetic data only."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import pytest

from citypods import joint_participants as jp

HASH = hashlib.sha256(b"Joint meeting of the City Council and Planning and Zoning").hexdigest()
BODIES = {"council", "pz", "cpac"}


def evidence(kind: str = "provider_title") -> dict:
    return {"kind": kind, "ref": "record:title", "quote_hash": HASH, "captured": "2026-11-29"}


def participant(body_id: str, label: str, status: str = "proven", **extra) -> dict:
    row = {"body_id": body_id, "label": label, "status": status, "evidence": [evidence()]}
    return {**row, **extra}


def row(uid: str = "uid-1", seq: int = 1, supersedes=None, parts=None) -> dict:
    return {
        "schema": 1,
        "uid": uid,
        "participants": parts
        or [participant("pz", "Planning and Zoning"), participant("council", "City Council")],
        "official_label": "City Council / Planning and Zoning Joint Meeting",
        "decided_by": "reviewed-pr",
        "seq": seq,
        "supersedes": supersedes,
        "recorded": "2026-11-29",
    }


def text(*rows: dict) -> str:
    return "\n".join(json.dumps(r) for r in rows) + "\n"


def parse(*rows: dict, **kw):
    return jp.parse_ledger(text(*rows), body_ids=BODIES, **kw)


def test_valid_row_and_sorted_proven_participants():
    rows = parse(row())
    assert jp.proven_participants(rows)["uid-1"][0].body_id == "council"
    assert [p.body_id for p in jp.proven_participants(rows)["uid-1"]] == ["council", "pz"]


def test_three_body_all_proven_provider_title_alone_sufficient():
    parts = [participant(b, b.upper()) for b in ("cpac", "council", "pz")]
    got = jp.proven_participants(parse(row(parts=parts)))["uid-1"]
    assert [p.body_id for p in got] == ["council", "cpac", "pz"]


def test_unproven_recorded_but_never_indexed():
    parts = [
        participant("council", "City Council"),
        participant("pz", "P&Z", status="unproven", evidence=[], note="roll call unclear"),
    ]
    rows = parse(row(parts=parts))
    assert [p.body_id for p in jp.proven_participants(rows)["uid-1"]] == ["council"]
    only_unproven = [participant("pz", "P&Z", status="unproven", evidence=[], note="n")]
    assert jp.proven_participants(parse(row(parts=only_unproven))) == {}


def bad(mutate, match: str, **kw):
    r = copy.deepcopy(row())
    mutate(r)
    with pytest.raises(jp.LedgerError, match=match):
        parse(r, **kw)


def test_rejections():
    bad(lambda r: r["participants"][0].update(body_id="nope"), "unknown body")
    bad(lambda r: r["participants"][1].update(body_id="pz"), "duplicate body_id")
    bad(lambda r: r["participants"][0].update(evidence=[]), "requires evidence")
    bad(
        lambda r: r["participants"][0]["evidence"][0].update(kind="agenda_topic"),
        "not in",
    )
    bad(lambda r: r["participants"][0].update(status="maybe"), "status")
    bad(lambda r: r["participants"][0]["evidence"][0].update(quote_hash="abc"), "SHA256")
    bad(lambda r: r["participants"][0].update(body="free text"), "unexpected field")
    bad(lambda r: r.update(schema=2), "schema")
    bad(lambda r: r.update(schema=True), "schema")
    bad(lambda r: r.update(schema=1.0), "schema")
    bad(lambda r: r.update(decided_by={}), "decided_by")
    bad(lambda r: r["participants"][0].update(status=[]), "status")
    bad(lambda r: r.update(participants=[]), "nonempty list")
    bad(lambda r: r.update(decided_by="bot"), "decided_by")
    bad(lambda r: r.update(recorded="Nov 29"), "YYYY-MM-DD")
    bad(lambda r: r.update(extra=1), "unexpected field")
    bad(lambda r: r.update(uid="other"), "unknown episode UID", known_uids={"uid-1"})
    bad(lambda r: r.update(seq=True), "seq")


def test_bad_json_reports_line():
    with pytest.raises(jp.LedgerError, match="line 2: invalid JSON"):
        jp.parse_ledger(json.dumps(row()) + "\n{nope\n")


def test_append_only_seq_and_supersedes():
    second = row(seq=2, supersedes=1, parts=[participant("council", "City Council")])
    rows = parse(row(), second)
    assert [p.body_id for p in jp.proven_participants(rows)["uid-1"]] == ["council"]
    for rows_in, match in (
        ((row(seq=2),), "seq must be 1..N"),
        ((row(), row(seq=3, supersedes=1)), "seq must be 1..N"),
        ((row(), row(seq=2)), "supersedes must name"),
        ((row(), row(seq=2, supersedes=2)), "supersedes must name"),
        ((row(supersedes=1),), "cannot supersede"),
    ):
        with pytest.raises(jp.LedgerError, match=match):
            parse(*rows_in)


def test_seq_is_per_uid():
    rows = parse(row("a"), row("b"), row("a", seq=2, supersedes=1))
    assert set(jp.effective_rows(rows)) == {"a", "b"}


def test_unresolved_historical_uid_has_no_participants():
    rows = parse(row("uid-1"))
    assert "historical-uid" not in jp.proven_participants(rows)


def test_missing_file_is_empty_and_source_key_checked(tmp_path: Path):
    assert jp.load_source_ledger("austin", tmp_path) == []
    with pytest.raises(jp.LedgerError, match="invalid"):
        jp.load_source_ledger("../evil", tmp_path)


def test_load_source_ledger_names_file_on_error(tmp_path: Path):
    (tmp_path / "src.jsonl").write_text(text({**row(), "schema": 9}))
    with pytest.raises(jp.LedgerError, match="src.jsonl"):
        jp.load_source_ledger("src", tmp_path)
    (tmp_path / "ok.jsonl").write_text(text(row()))
    assert len(jp.load_source_ledger("ok", tmp_path, body_ids=BODIES)) == 1


def test_committed_ledgers_are_structurally_valid():
    for path in sorted(jp.LEDGER_DIR.glob("*.jsonl")):
        jp.load_source_ledger(path.stem)


def test_only_search_imports_the_ledger_module():
    root = Path(__file__).resolve().parent.parent / "citypods"
    users = [
        p.name
        for p in root.rglob("*.py")
        if p.name != "joint_participants.py" and "joint_participants" in p.read_text()
    ]
    # Search is the sole reader (review/63 step 2); feeds, audio and records never import it.
    assert users == ["search.py"]
