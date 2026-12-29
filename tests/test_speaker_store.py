"""The private diarization/voiceprint store and the one-time copy into it (review/76 §6)."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from citypods.speaker_store import (
    LEGACY_EVALUATION,
    LEGACY_REGISTRY,
    LEGACY_TURN_EVIDENCE,
    SpeakerStore,
    SpeakerStoreUnavailable,
    meeting_key,
    open_speaker_store,
    pack_meeting,
    unpack_meeting,
)
from citypods.statesync import STATE_PREFIX, pull_state, push_state
from citypods.storage.local import LocalStorage
from scripts.migrate_speaker_store import migrate


def _bucket(root: Path) -> LocalStorage:
    return LocalStorage(root=root, url_prefix=f"private://{root.name}")


def _put_json(storage: LocalStorage, tmp_path: Path, name: str, value: object) -> None:
    path = tmp_path / "upload.json"
    path.write_text(json.dumps(value))
    storage.put_file(f"{STATE_PREFIX}/{name}", path, "application/json")


@pytest.mark.parametrize(
    "vector",
    [
        np.random.default_rng(1).standard_normal(192).astype(np.float32).tolist(),
        [0.1, 0.2, 1 / 3],  # not representable as float32
    ],
)
def test_a_meeting_round_trips_exactly(vector):
    evidence = {
        "spec_hash": "spec",
        "turns": [
            {"start": 0.0, "end": 1.5, "cluster": "0", "embedding": vector},
            {"start": 1.5, "end": 2.0, "cluster": "1"},
        ],
    }
    assert unpack_meeting(pack_meeting(evidence)) == evidence


def test_each_meeting_is_its_own_object(tmp_path):
    store = SpeakerStore(_bucket(tmp_path / "private"))
    assert store.meeting("a/b") is None
    store.save_meeting("a/b", spec_hash="one", turns=[{"start": 0.0, "embedding": [0.5]}])
    store.save_meeting("c", spec_hash="two", turns=[])
    assert meeting_key("a/b") == "speakers/meetings/a%2Fb.npz"
    assert store.meeting("a/b")["turns"] == [{"start": 0.0, "embedding": [0.5]}]
    assert store.meeting("c") == {"spec_hash": "two", "turns": []}


def test_voiceprints_are_read_per_speaker_and_recipe(tmp_path):
    store = SpeakerStore(_bucket(tmp_path / "private"))
    references = [{"embedding_recipe": "a"}, {"embedding_recipe": "b"}]
    store.save_registry({"people": {"spk": {"references": references}}})
    assert store.voiceprints("spk") == references
    assert store.voiceprints("spk", embedding_recipe="b") == references[1:]
    assert store.voiceprints("nobody") == []


def test_without_a_private_bucket_it_never_uses_the_public_one(tmp_path, monkeypatch):
    for name in ("B2_PRIVATE_BUCKET", "B2_PRIVATE_KEY_ID", "B2_PRIVATE_APP_KEY"):
        monkeypatch.delenv(name, raising=False)
    store = open_speaker_store(object(), tmp_path / "state")
    with pytest.raises(SpeakerStoreUnavailable, match="B2_PRIVATE_BUCKET"):
        store.save_meeting("uid", spec_hash="s", turns=[])

    local = open_speaker_store(_bucket(tmp_path / "public"), tmp_path / "state")
    local.save_evaluation({"reviews": []})
    assert (tmp_path / "state-private").is_dir()
    assert not list((tmp_path / "public").rglob("*.gz"))


def test_an_unmigrated_bucket_is_refused(tmp_path, monkeypatch):
    public, private = _bucket(tmp_path / "public"), _bucket(tmp_path / "private")
    _put_json(public, tmp_path, LEGACY_REGISTRY, {"people": {}})
    monkeypatch.setattr("citypods.storage.private_b2_from_env", lambda: private)
    with pytest.raises(SpeakerStoreUnavailable, match="migrate_speaker_store"):
        open_speaker_store(public, tmp_path / "state").registry()


@pytest.mark.parametrize("name", [LEGACY_TURN_EVIDENCE, LEGACY_EVALUATION])
def test_any_legacy_file_blocks_an_unmigrated_store(tmp_path, monkeypatch, name):
    public, private = _bucket(tmp_path / "public"), _bucket(tmp_path / "private")
    _put_json(public, tmp_path, name, {})
    monkeypatch.setattr("citypods.storage.private_b2_from_env", lambda: private)
    with pytest.raises(SpeakerStoreUnavailable):
        open_speaker_store(public, tmp_path / "state").evaluation()
    migrate(public, private, apply=True, delete_public=False)
    assert open_speaker_store(public, tmp_path / "state").registry()["people"] == {}


def test_an_unreadable_private_object_stops_the_public_delete(tmp_path):
    public, private = _bucket(tmp_path / "public"), _bucket(tmp_path / "private")
    _put_json(public, tmp_path, LEGACY_TURN_EVIDENCE, {"episodes": {"one": {"turns": []}}})
    broken = tmp_path / "broken"
    broken.write_bytes(b"not a meeting")
    private.put_file(meeting_key("one"), broken, "application/octet-stream")
    with pytest.raises(ValueError):
        migrate(public, private, apply=True, delete_public=True)
    assert public.exists(f"{STATE_PREFIX}/{LEGACY_TURN_EVIDENCE}")


def test_migration_copies_verifies_and_only_then_deletes(tmp_path):
    public, private = _bucket(tmp_path / "public"), _bucket(tmp_path / "private")
    attendance = {"speaker_id": "spk", "episode_uid": "one", "kind": "attendance"}
    turns = [{"start": 0.0, "end": 1.0, "cluster": "0", "embedding": [0.25, 0.5]}]
    _put_json(
        public,
        tmp_path,
        LEGACY_TURN_EVIDENCE,
        {"version": 1, "episodes": {"one": {"spec_hash": "s", "turns": turns}}},
    )
    _put_json(public, tmp_path, LEGACY_REGISTRY, {"people": {}, "history": [attendance] * 3})
    _put_json(public, tmp_path, LEGACY_EVALUATION, {"reviews": [{"candidate_id": "c"}]})
    legacy = f"{STATE_PREFIX}/{LEGACY_TURN_EVIDENCE}"

    dry = migrate(public, private, apply=False, delete_public=False)
    assert dry["meetings"] == 1 and dry["duplicate_attendance_dropped"] == 2
    assert not SpeakerStore(private).has_registry()

    migrate(public, private, apply=True, delete_public=False)
    store = SpeakerStore(private)
    assert store.meeting("one") == {"spec_hash": "s", "turns": turns}
    assert store.registry()["history"] == [attendance]
    assert store.evaluation() == {"reviews": [{"candidate_id": "c"}]}
    assert public.exists(legacy)

    # A rerun never overwrites what the lanes have written since.
    store.save_evaluation({"reviews": []})
    migrate(public, private, apply=True, delete_public=True)
    assert store.evaluation() == {"reviews": []}
    assert not public.exists(legacy)


def test_state_sync_never_moves_speaker_data_through_the_public_bucket(tmp_path):
    public = _bucket(tmp_path / "public")
    source, target = tmp_path / "source", tmp_path / "target"
    source.mkdir()
    (source / LEGACY_REGISTRY).write_text("{}")
    push_state(public, source)
    assert not public.exists(f"{STATE_PREFIX}/{LEGACY_REGISTRY}")

    _put_json(public, tmp_path, LEGACY_TURN_EVIDENCE, {})
    pull_state(public, target)
    assert not (target / LEGACY_TURN_EVIDENCE).exists()
