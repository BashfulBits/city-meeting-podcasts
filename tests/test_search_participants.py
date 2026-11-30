"""Search document participants from the review/63 ledger (step 2); synthetic data, no network."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import citypods.search as search_mod
from citypods import joint_participants as jp
from citypods.models import City, Episode
from citypods.records import episode_to_record, records_path, save_records, source_key
from citypods.search import build_search_index

HASH = hashlib.sha256(b"title").hexdigest()


def _city(slug: str, title: str) -> City:
    return City(
        slug=slug,
        provider="faketest",
        source={"url": "https://example.test/archive"},
        podcast_title=title,
        podcast_author="City of Austin, TX",
        podcast_email="",
        podcast_description="",
        city_entity="austin-tx",
        state="TX",
    )


def _episode(uid: str, body: str, day: int, title: str = "Meeting") -> Episode:
    return Episode(
        guid=f"guid-{uid}",
        uid=uid,
        title=title,
        body=body,
        published=datetime(2026, 7, day, tzinfo=UTC),
        video_url="https://example.test/video/1",
    )


def _part(body_id: str, label: str, status: str = "proven") -> dict:
    ev = [{"kind": "provider_title", "ref": "record:title", "quote_hash": HASH, "captured": "d"}]
    ev[0]["captured"] = "2026-11-29"
    row = {"body_id": body_id, "label": label, "status": status}
    return row | ({"evidence": ev} if status == "proven" else {"evidence": [], "note": "unclear"})


def _row(uid: str, parts: list[dict]) -> str:
    return json.dumps(
        {
            "schema": 1,
            "uid": uid,
            "participants": parts,
            "official_label": "City Council / Planning and Zoning Joint Meeting",
            "decided_by": "reviewed-pr",
            "seq": 1,
            "supersedes": None,
            "recorded": "2026-11-29",
        }
    )


JOINT = "City Council / Planning and Zoning Joint Meeting"
CITIES = [_city("council", "City Council"), _city("pz", "Planning and Zoning Commission")]


def _build(tmp_path, ledger_text: str | None, extra=()):
    episodes = [
        _episode("joint", JOINT, 4),
        _episode("council-only", "City Council", 3, "Council agenda: zoning and P&Z topics"),
        _episode("historical", "City Council / Planning and Zoning Joint Meeting", 2),
        *extra,
    ]
    src = source_key(CITIES[0])
    save_records(tmp_path / "state", src, {e.uid: episode_to_record(e) for e in episodes})
    ledger = tmp_path / "ledger"
    ledger.mkdir(exist_ok=True)
    if ledger_text is not None:
        (ledger / f"{src}.jsonl").write_text(ledger_text + "\n")
    cache: dict = {}
    manifest = build_search_index(
        tmp_path / "state",
        CITIES,
        tmp_path / "docs",
        "https://site.test",
        cache=cache,
        participants_dir=ledger,
    )
    shard = None
    if manifest is not None:
        shard = json.loads((tmp_path / "docs" / "data" / "search" / f"{src}.json").read_text())
    return src, manifest, shard, cache


def _docs(shard) -> dict:
    return {d["uid"]: d for d in shard["documents"]}


def test_versions_bumped_for_additive_fields():
    assert search_mod.SEARCH_SCHEMA_VERSION == 4
    assert search_mod.SEARCH_CACHE_VERSION == "5"


def test_joint_uid_gets_sorted_proven_participants_and_keeps_label(tmp_path):
    parts = [_part("pz", "Planning and Zoning Commission"), _part("council", "City Council")]
    _, manifest, shard, _ = _build(tmp_path, _row("joint", parts))
    docs = _docs(shard)
    assert docs["joint"]["participants"] == [
        {"body_id": "council", "label": "City Council"},
        {"body_id": "pz", "label": "Planning and Zoning Commission"},
    ]
    assert docs["joint"]["official_label"] == docs["joint"]["body"] == JOINT


def test_negatives_and_unresolved_historical_stay_label_only(tmp_path):
    _, _, shard, _ = _build(tmp_path, _row("joint", [_part("pz", "Planning and Zoning")]))
    for uid in ("council-only", "historical"):
        assert "participants" not in _docs(shard)[uid]
        assert "official_label" not in _docs(shard)[uid]


def test_unproven_never_indexed(tmp_path):
    parts = [_part("pz", "Planning and Zoning", status="unproven")]
    _, _, shard, _ = _build(tmp_path, _row("joint", parts))
    assert "participants" not in _docs(shard)["joint"]


def test_no_ledger_documents_have_no_new_fields(tmp_path):
    _, _, shard, _ = _build(tmp_path, None)
    assert all("participants" not in d and "official_label" not in d for d in shard["documents"])


def test_participants_are_not_ranked_search_fields():
    assert "participants" not in search_mod.SEARCH_FIELDS
    assert "official_label" not in search_mod.SEARCH_FIELDS


def test_manifest_facets_include_participant_bodies_counted_once(tmp_path):
    parts = [_part("pz", "Planning and Zoning Commission"), _part("council", "City Council")]
    _, manifest, _, _ = _build(tmp_path, _row("joint", parts))
    entry = manifest["shards"][0]
    assert entry["bodies"] == sorted({JOINT, "City Council", "Planning and Zoning Commission"})
    assert entry["body_coverage"]["Planning and Zoning Commission"]["episode_count"] == 1
    # Council: its own meeting plus the joint UID once (the joint doc's body label differs).
    assert entry["body_coverage"]["City Council"]["episode_count"] == 2
    assert entry["episode_count"] == 3


def test_ledger_edit_changes_only_affected_hashes():
    records = {
        "joint": episode_to_record(_episode("joint", JOINT, 4)),
        "other": episode_to_record(_episode("other", "City Council", 3)),
    }
    one = (jp.Participant("pz", "P&Z", "proven", ()),)
    two = (*one, jp.Participant("council", "Council", "proven", ()))
    h = search_mod._shard_hash
    base = {u: h({u: r}, CITIES, "/", participants={}) for u, r in records.items()}
    with_one = {u: h({u: r}, CITIES, "/", participants={"joint": one}) for u, r in records.items()}
    with_two = {u: h({u: r}, CITIES, "/", participants={"joint": two}) for u, r in records.items()}
    assert with_one["other"] == base["other"] == with_two["other"]
    assert len({base["joint"], with_one["joint"], with_two["joint"]}) == 3


def test_invalid_ledger_holds_build_without_writing(tmp_path):
    bad = _row("joint", [_part("not-a-body", "X")])
    src, manifest, _, _ = _build(tmp_path, bad)
    assert manifest is None
    assert not (tmp_path / "docs" / "data" / "search" / f"{src}.json").exists()


def test_ledger_for_unknown_uid_holds_build(tmp_path):
    _, manifest, _, _ = _build(tmp_path, _row("ghost", [_part("pz", "P&Z")]))
    assert manifest is None


def test_records_and_page_urls_untouched(tmp_path):
    src = source_key(CITIES[0])
    _build(tmp_path, None)
    before_urls = {u: d["page_url"] for u, d in _docs_of(tmp_path, src).items()}
    path = records_path(tmp_path / "state", src)
    before_records = path.read_bytes()
    ledger = tmp_path / "ledger"
    (ledger / f"{src}.jsonl").write_text(_row("joint", [_part("pz", "Planning and Zoning")]) + "\n")
    manifest = build_search_index(
        tmp_path / "state",
        CITIES,
        tmp_path / "docs",
        "https://site.test",
        cache={},
        participants_dir=ledger,
    )
    assert manifest is not None
    assert path.read_bytes() == before_records
    after = _docs_of(tmp_path, src)
    assert {u: d["page_url"] for u, d in after.items()} == before_urls
    assert "participants" in after["joint"]


def _docs_of(tmp_path, src) -> dict:
    shard = json.loads((tmp_path / "docs" / "data" / "search" / f"{src}.json").read_text())
    return _docs(shard)
