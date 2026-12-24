"""Tests for citypods/duplicate_carry.py and the prune script's use of it."""

from __future__ import annotations

import copy
import json
import shutil
from contextlib import contextmanager
from pathlib import Path

import scripts.prune_duplicate_uids as prune
from citypods.duplicate_carry import carry_over
from citypods.judging.subjects import tag_subject_id
from citypods.records import (
    episode_to_record,
    load_records,
    record_to_episode,
    referenced_audio_keys,
    save_records,
)

OLD, NEW = "a" * 16, "b" * 16
CANDIDATE = {"id": "zoning", "episode_uid": OLD, "evidence": [{"where": "agenda", "span": "lot"}]}


def _record(uid: str, view: int, *, start: float = 0.0) -> dict:
    url = f"https://fortworthgov.granicus.com/DownloadFile.php?view_id={view}&clip_id=7"
    return {
        "uid": uid,
        "provider_guid": url,
        "video_url": url,
        "body": "Zoning Commission",
        "published": "2026-01-01T00:00:00+00:00",
        "audio": {"key": f"granicus/src/{uid}-spec.m4a"},
        "timeline": {"segments": [{"kind": "source", "source_start": start, "served_start": 0.0}]},
    }


def _worked_record(uid: str, view: int, **kwargs) -> dict:
    record = _record(uid, view, **kwargs)
    record["transcript"] = {
        "key": f"transcripts/src/{uid}-asr-r1.vtt",
        "url": f"https://cdn.example/transcripts/src/{uid}-asr-r1.vtt",
        "words_key": f"transcripts/src/{uid}-asr-r1.words.json",
    }
    record["llm_tag_candidates"] = [copy.deepcopy(CANDIDATE)]
    record["judging"] = {
        "subjects": {tag_subject_id(uid, CANDIDATE): {"task": "tag", "judgments": [{"value": 1}]}}
    }
    record["links"] = {"minutes": "https://city.example/minutes.pdf"}
    record["stage_completion"] = {"transcript": {"state": "complete"}}
    return record


def test_carry_over_fills_gaps_and_rekeys_to_the_kept_record():
    kept, removed = _record(NEW, 10), _worked_record(OLD, 12)

    moved, reason = carry_over(kept, removed)

    assert reason is None
    assert {"transcript", "llm_tag_candidates", "judging", "links"} <= set(moved)
    assert kept["llm_tag_candidates"][0]["episode_uid"] == NEW
    assert list(kept["judging"]["subjects"]) == [tag_subject_id(NEW, CANDIDATE)]
    assert kept["stage_completion"]["transcript"] == {"state": "complete"}
    assert kept["audio"]["key"] == f"granicus/src/{NEW}-spec.m4a"


def test_carry_over_never_replaces_what_the_kept_record_has():
    kept, removed = _worked_record(NEW, 10), _worked_record(OLD, 12)
    kept["transcript"]["key"] = "transcripts/src/own.vtt"

    moved, reason = carry_over(kept, removed)

    assert reason is None
    assert "transcript" not in moved
    assert kept["transcript"]["key"] == "transcripts/src/own.vtt"


def test_carry_over_holds_a_transcript_timed_against_a_different_cut():
    kept, removed = _record(NEW, 10), _worked_record(OLD, 12, start=80.0)
    before = copy.deepcopy(kept)

    moved, reason = carry_over(kept, removed)

    assert moved == []
    assert "different cut" in reason
    assert kept == before


class _Storage:
    def __init__(self, root: Path, keys: list[str]):
        self.root = root
        for key in keys:
            self.put_bytes(key, key.encode())

    def put_bytes(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def exists(self, key: str) -> bool:
        return (self.root / key).is_file()

    def list_objects(self, prefix: str):
        return [(prefix, None)] if self.exists(prefix) else []

    def get_file(self, key: str, dest: Path) -> bool:
        if not self.exists(key):
            return False
        shutil.copyfile(self.root / key, dest)
        return True

    def put_file(self, key: str, path: Path, content_type: str) -> str:
        self.put_bytes(key, Path(path).read_bytes())
        return key


def _planned() -> list:
    return [prune.PlannedRemoval(OLD, "orphaned-duplicate-recording", (NEW,), "", "")]


def test_apply_carry_refiles_the_transcript_under_the_kept_uid(tmp_path):
    removed = _worked_record(OLD, 12)
    records = {NEW: _record(NEW, 10), OLD: removed}
    storage = _Storage(tmp_path, [removed["transcript"]["key"], removed["transcript"]["words_key"]])

    removals, moved, held = prune.apply_carry(records, _planned(), storage)

    assert [r.uid for r in removals] == [OLD]
    assert held == []
    assert moved["transcript"] == 1
    transcript = records[NEW]["transcript"]
    assert transcript["key"] == f"transcripts/src/{NEW}-asr-r1.vtt"
    assert transcript["url"].endswith(f"/{NEW}-asr-r1.vtt")
    assert storage.exists(transcript["key"]) and storage.exists(transcript["words_key"])


def test_apply_carry_holds_a_record_whose_file_cannot_be_copied(tmp_path):
    records = {NEW: _record(NEW, 10), OLD: _worked_record(OLD, 12)}
    before = copy.deepcopy(records)

    removals, _, held = prune.apply_carry(records, _planned(), _Storage(tmp_path, []))

    assert removals == []
    assert held == [(OLD, "a file could not be copied")]
    assert records == before


def test_apply_archives_the_removed_record_and_keeps_its_files_referenced(tmp_path, monkeypatch):
    removed = _worked_record(OLD, 12)
    records = {NEW: _record(NEW, 10), OLD: removed}
    storage = _Storage(
        tmp_path / "bucket",
        [removed["transcript"]["key"], removed["transcript"]["words_key"]],
    )
    pulled: list[Path] = []
    city = type("City", (), {"slug": "zoning", "source": {}})()

    def _pull(_storage, state_dir, **_kwargs):
        save_records(state_dir, "src", records)
        pulled.append(state_dir)

    after: dict = {}

    def _publish(_storage, state_dir, rels, **_kwargs):
        # Copy the pushed state out before the script's temporary directory goes away.
        shutil.copytree(state_dir, tmp_path / "state", dirs_exist_ok=True)
        after.setdefault("rels", []).extend(rels)
        return True

    @contextmanager
    def _lock(*_args, **_kwargs):
        yield lambda: None

    monkeypatch.setattr(prune, "load_site_config", lambda _p: {})
    monkeypatch.setattr(prune, "load_city_configs", lambda *_a: [city])
    monkeypatch.setattr(prune, "source_key", lambda _c: "src")
    monkeypatch.setattr(prune, "make_storage", lambda *_a: storage)
    monkeypatch.setattr(prune, "pull_state", _pull)
    monkeypatch.setattr(prune, "fetch_remote_records", lambda *_a: copy.deepcopy(records))
    monkeypatch.setattr(prune, "record_write_lock", _lock)
    monkeypatch.setattr(prune, "publish_manifest_entries", _publish)
    monkeypatch.setattr(
        prune,
        "_live_uids_for_cities",
        lambda *_a: ({NEW: records[NEW]["provider_guid"]}, frozenset()),
    )

    assert prune.main(["--apply"]) == 0

    state = tmp_path / "state"
    assert set(load_records(state, "src")) == {NEW}
    assert load_records(state, "src")[NEW]["absorbed_uids"] == [OLD]
    listed = json.loads((state / "archive/pruned-uids/src.json").read_text())
    assert set(listed["removed"]) == {OLD}
    (archive,) = (state / "archive/pruned-duplicates/src").glob("*.json")
    assert set(json.loads(archive.read_text())["episodes"]) == {OLD}
    referenced = referenced_audio_keys(state)
    assert removed["transcript"]["key"] in referenced
    assert f"transcripts/src/{NEW}-asr-r1.vtt" in referenced
    assert removed["audio"]["key"] not in referenced


def test_carry_over_holds_timed_work_when_nothing_shows_the_clocks_match():
    kept, removed = _record(NEW, 10), _worked_record(OLD, 12)
    del kept["timeline"], removed["timeline"]

    assert "different cut" in carry_over(kept, removed)[1]


def test_apply_carry_does_not_reuse_another_duplicates_half_finished_copy(tmp_path):
    removed = _worked_record(OLD, 12)
    records = {NEW: _record(NEW, 10), OLD: removed}
    storage = _Storage(tmp_path, [removed["transcript"]["key"], removed["transcript"]["words_key"]])
    storage.put_bytes(f"transcripts/src/{NEW}-asr-r1.vtt", b"someone else's words")

    removals, _, held = prune.apply_carry(records, _planned(), storage)

    assert removals == []
    assert held == [(OLD, "a file could not be copied")]


def test_archived_records_keep_chapter_art_but_not_audio(tmp_path):
    record = _record(OLD, 12)
    record["audio"]["embedded"] = {
        "key": "granicus/src/x.mp3",
        "chapters": [{"img": "https://cdn.example/slides/abc/art.jpg"}],
    }
    path = tmp_path / "archive/pruned-duplicates/src/1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"episodes": {OLD: record}}))

    assert referenced_audio_keys(tmp_path) == {"slides/abc/art.jpg"}


def test_absorbed_uids_survive_an_episode_round_trip():
    record = {"uid": NEW, "published": "2026-01-01T00:00:00+00:00", "absorbed_uids": [OLD]}

    assert episode_to_record(record_to_episode(record))["absorbed_uids"] == [OLD]
