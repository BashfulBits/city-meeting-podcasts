"""Tests for scripts/reparse_legacy_minutes_rosters.py."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from citypods.stages import MINUTES_ROSTER_PARSER_VERSION, MinutesTextStage
from scripts.reparse_legacy_minutes_rosters import (
    legacy_status,
    parse_minutes_document,
    plan_record_update,
    plan_source,
)


class _FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def exists(self, key: str) -> bool:
        return key in self.objects

    def put_file(self, key: str, path, content_type: str) -> str:
        self.objects[key] = Path(path).read_bytes()
        return self.public_url(key)

    def public_url(self, key: str) -> str:
        return f"https://cdn/{key}"


def _record(status: str = "parsed@4") -> dict:
    url = "https://city.example/minutes.pdf"
    return {
        "uid": "uid1",
        "provider_guid": "guid1",
        "title": "City Council",
        "published": "2026-09-01T09:00:00+00:00",
        "video_url": "https://city.example/video.mp4",
        "links": {
            "minutes": url,
            "minutes_text_artifact_key": "documents/src/uid1/minutes-text-old",
        },
        "minutes_text": {"url": url, "attempts": 0, "last_attempt": "2026-10-01T00:00:00Z"},
        "minutes_votes": {"url": "https://cdn/old-votes", "items": [{"old": True}]},
        "minutes_roster": {
            "url": "https://cdn/old-roster",
            "members": [{"name": "Wrong Person", "status": "present"}],
            "status": status,
        },
        "stage_completion": {
            "minutes_text": {
                "state": "complete-empty",
                "version": "1",
                "input_fingerprint": "old",
                "output": None,
            }
        },
    }


def _plan(rec: dict, stored, *, storage=None, publish: bool = False):
    return plan_record_update(
        rec,
        stored=stored,
        source="src",
        uid="uid1",
        city=SimpleNamespace(provider="civicclerk"),
        storage=storage or _FakeStorage(),
        publish=publish,
        now=datetime(2026, 12, 29, tzinfo=UTC),
    )


def test_legacy_status_only_matches_older_parser_status_with_minutes_link() -> None:
    assert legacy_status(_record("parsed@4")) == "parsed@4"
    assert legacy_status(_record(f"parsed@{MINUTES_ROSTER_PARSER_VERSION}")) is None
    rec = _record("empty@2")
    rec["links"].pop("minutes")
    assert legacy_status(rec) is None


def test_plan_record_update_reparses_stored_text_and_restamps_marker() -> None:
    storage = _FakeStorage()
    text = "City Council Meeting MINUTES\nPRESENT: Mayor Ann Lee, Bob Roe, Cara Poe\n"
    roster, _ = parse_minutes_document("https://city.example/minutes.pdf", text)
    assert [row["name"] for row in roster] == ["Ann Lee", "Bob Roe", "Cara Poe"]

    updated, plan = _plan(
        _record(),
        (text, 2, "native"),
        storage=storage,
        publish=True,
    )

    assert plan.action == "parsed"
    assert plan.new_status == f"parsed@{MINUTES_ROSTER_PARSER_VERSION}"
    assert [row["name"] for row in updated["minutes_roster"]["members"]] == [
        "Ann Lee",
        "Bob Roe",
        "Cara Poe",
    ]
    assert updated["minutes_roster"]["url"] != "https://cdn/old-roster"
    assert updated["minutes_votes"]["url"] != "https://cdn/old-votes"
    assert updated["links"]["minutes_text_artifact_key"].startswith(
        "documents/src/uid1/minutes-text-"
    )
    assert updated["minutes_text"]["attempts"] == 0
    assert updated["minutes_text"]["last_attempt"] == "2026-12-29T00:00:00+00:00"
    marker = updated["stage_completion"]["minutes_text"]
    assert marker["version"] == MinutesTextStage.version
    assert marker["input_fingerprint"] != "old"
    assert len(storage.objects) == 3


def test_plan_record_update_clears_stale_lists_when_stored_text_unusable() -> None:
    updated, plan = _plan(_record("parsed@2"), None)

    assert plan.action == "unverified"
    assert plan.new_status == f"unverified@{MINUTES_ROSTER_PARSER_VERSION}"
    assert updated["minutes_roster"]["members"] == []
    assert updated["minutes_roster"]["url"] == "https://cdn/old-roster"
    assert updated["minutes_votes"]["items"] == []
    assert updated["minutes_votes"]["url"] == "https://cdn/old-votes"
    assert updated["stage_completion"]["minutes_text"]["version"] == MinutesTextStage.version


def test_plan_source_propagates_storage_read_failure_instead_of_clearing() -> None:
    class _FailingStorage(_FakeStorage):
        def exists(self, key: str) -> bool:
            return True

        def get_file(self, key: str, path, *, deadline_at=None) -> bool:
            raise RuntimeError("storage read unavailable")

    with pytest.raises(RuntimeError, match="storage read unavailable"):
        plan_source(
            {"uid1": _record("parsed@4")},
            source="src",
            city=SimpleNamespace(provider="civicclerk"),
            storage=_FailingStorage(),
            uids=None,
            publish=False,
            now=datetime(2026, 12, 29, tzinfo=UTC),
        )


def test_main_apply_writes_updated_record_and_manifest(tmp_path, monkeypatch) -> None:
    import json
    from contextlib import contextmanager

    import scripts.reparse_legacy_minutes_rosters as reparse

    remote = {"uid1": _record("empty@2")}
    written: dict[str, bytes] = {}

    class _CaptureStorage(_FakeStorage):
        def list_objects(self, prefix=""):
            return []

        def put_file(self, key: str, path, content_type: str) -> str:
            written[key] = Path(path).read_bytes()
            return super().put_file(key, path, content_type)

    storage = _CaptureStorage()

    @contextmanager
    def fake_lock(*args, **kwargs):
        yield lambda: None

    monkeypatch.setattr(
        reparse,
        "load_site_config",
        lambda path: {"defaults": {}},
    )
    monkeypatch.setattr(
        reparse,
        "load_city_configs",
        lambda path, defaults: [SimpleNamespace(slug="city", provider="civicclerk")],
    )
    monkeypatch.setattr(reparse, "source_key", lambda city: "src")
    monkeypatch.setattr(reparse, "make_storage", lambda *a, **k: storage)
    monkeypatch.setattr(reparse, "pull_state", lambda *a, **k: 0)
    monkeypatch.setattr(reparse, "record_write_lock", fake_lock)
    monkeypatch.setattr(reparse, "fetch_remote_records", lambda s, sk: dict(remote))
    monkeypatch.setattr(reparse, "_stored_for_record", lambda rec, *, uid, storage: None)
    manifest_status: dict[str, str] = {}

    def fake_manifest(storage_arg, state_dir, rel_paths, **kwargs):
        saved = json.loads((Path(state_dir) / rel_paths[0]).read_text())["episodes"]["uid1"]
        manifest_status["status"] = saved["minutes_roster"]["status"]
        return True

    monkeypatch.setattr(reparse, "publish_manifest_entries", fake_manifest)

    assert reparse.main(["--apply"]) == 0
    assert manifest_status["status"] == f"unverified@{MINUTES_ROSTER_PARSER_VERSION}"
    assert "state/sources/src/episodes.json" in written
    saved = json.loads(written["state/sources/src/episodes.json"])["episodes"]["uid1"]
    assert saved["minutes_roster"]["status"] == (f"unverified@{MINUTES_ROSTER_PARSER_VERSION}")
    assert saved["stage_completion"]["minutes_text"]["version"] == MinutesTextStage.version
