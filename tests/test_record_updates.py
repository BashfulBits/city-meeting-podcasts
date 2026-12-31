"""Small update files over a source's records (review/80)."""

import copy
import gzip
import json
import os
import random
import time

import pytest

from citypods import record_updates as ru
from citypods.records import load_records, protected_blocks_for_lane, save_records
from citypods.statesync import (
    TransientStateSyncError,
    fetch_remote_records,
    pull_state,
    push_record_changes,
    push_records_merged,
    push_state,
    put_remote_records,
    reconcile_state,
    snapshot_records,
)
from citypods.storage.local import LocalStorage

SK = "src1"


class Bucket(LocalStorage):
    """Counts traffic per key prefix, and can run a hook when a key is read."""

    def __init__(self, root):
        super().__init__(root=root, url_prefix="https://x")
        self.puts, self.gets, self.on_get = [], [], None

    def put_file(self, key, local_path, content_type):
        self.puts.append((key, os.path.getsize(local_path)))
        return super().put_file(key, local_path, content_type)

    def get_file(self, key, local_path, *, deadline_at=None):
        self.gets.append(key)
        if self.on_get:
            self.on_get(key)
        return super().get_file(key, local_path)


@pytest.fixture
def bucket(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_RECORD_UPDATES", "1")
    bucket = Bucket(tmp_path / "bucket")
    records = {
        f"u{i}": {"uid": f"u{i}", "title": "t", "audio": {"url": "a"}, "pad": "x" * 2000}
        for i in range(50)
    }
    ru.put_base(bucket, SK, records, 0)
    bucket.puts.clear()
    return bucket


def _pull(bucket, path, **kwargs):
    pull_state(bucket, path, log=lambda _m: None, **kwargs)
    return load_records(path, SK)


def _push(bucket, state, lane, edits, **kwargs):
    records = load_records(state, SK)
    for uid, blocks in edits.items():
        records[uid] = {**records[uid], **blocks}
    save_records(state, SK, records)
    return push_records_merged(
        bucket,
        state,
        [SK],
        protected_blocks=protected_blocks_for_lane(lane),
        lane=lane,
        log=lambda _m: None,
        **kwargs,
    )


def _updates(bucket):
    return [u.seq for u in ru.list_updates(bucket, SK).get(SK, [])]


# --- differences -------------------------------------------------------------------------------


def _value(rng, depth=0):
    kind = rng.randrange(7 if depth < 3 else 5)
    if kind < 5:
        return [rng.randrange(3), rng.random(), None, rng.choice([True, False]), "é\n" * kind][kind]
    if kind == 5:
        return [_value(rng, depth + 1) for _ in range(rng.randrange(3))]
    return {rng.choice("abcdef"): _value(rng, depth + 1) for _ in range(rng.randrange(5))}


def test_a_difference_always_reproduces_the_target_exactly():
    rng = random.Random(7)
    for _ in range(3000):
        before = {rng.choice("abcdef"): _value(rng) for _ in range(5)}
        after = copy.deepcopy(before)
        for _ in range(3):
            after[rng.choice("abcdef")] = _value(rng)
            after.pop(rng.choice("abcdef"), None)
        change = ru.decode_update(ru.encode_update(ru.diff(before, after), lane="x"))
        for _ in range(2):  # and applying it again changes nothing
            ru.apply(before, change)
            assert before == after
        assert ru.diff(before, after) == {}


# --- saving ------------------------------------------------------------------------------------


def test_a_save_uploads_only_what_changed(bucket, tmp_path):
    state = tmp_path / "s"
    _pull(bucket, state)
    assert _push(bucket, state, "transcribe", {"u3": {"transcript": {"key": "k"}}}) == 1

    assert [key for key, _size in bucket.puts] == [ru.update_key(SK, 1)]
    assert bucket.puts[0][1] < 400
    assert fetch_remote_records(bucket, SK)["u3"]["transcript"] == {"key": "k"}
    assert _pull(bucket, tmp_path / "other")["u3"]["transcript"] == {"key": "k"}


def test_an_unchanged_base_is_not_downloaded_again(bucket, tmp_path):
    state = tmp_path / "s"
    # A manifest makes the pull keep stamps, as in production.
    push_state(bucket, _seeded(tmp_path, bucket))
    _pull(bucket, state)
    _push(bucket, tmp_path / "s", "transcribe", {"u1": {"transcript": {"key": "a"}}})
    bucket.gets.clear()
    _push(bucket, state, "transcribe", {"u2": {"transcript": {"key": "b"}}})
    assert _pull(bucket, state)["u1"]["transcript"] == {"key": "a"}
    assert ru.base_key(SK) not in bucket.gets


def _seeded(tmp_path, bucket):
    seed = tmp_path / "seed"
    save_records(seed, SK, fetch_remote_records(bucket, SK))
    return seed


def test_a_save_that_changes_nothing_uploads_nothing(bucket, tmp_path):
    state = tmp_path / "s"
    _pull(bucket, state)
    assert _push(bucket, state, "transcribe", {"u3": {}}) == 1
    assert bucket.puts == []


@pytest.mark.parametrize("seed", range(6))
def test_same_records_as_whole_file_saves_under_any_interleaving(tmp_path, monkeypatch, seed):
    """Random lanes pull, edit and push stale copies; both storage forms must always agree."""
    monkeypatch.setattr(ru, "COMPACT_MAX_UPDATES", 4)
    rng = random.Random(seed)
    base = {f"u{i}": {"uid": f"u{i}", "links": {"page": "p"}} for i in range(6)}
    buckets = {mode: Bucket(tmp_path / f"b{mode}") for mode in "01"}
    for store in buckets.values():
        ru.put_base(store, SK, base, 0)
    blocks = {"audio": "audio", "transcribe": "transcript", "tag": "tags", "judge": "judging"}
    for lane in blocks:
        for mode, store in buckets.items():
            _pull(store, tmp_path / f"{mode}{lane}")
    for step in range(40):
        lane = rng.choice(sorted(blocks))
        repull, uid = rng.random() < 0.4, f"u{rng.randrange(6)}"
        edit = {uid: {blocks[lane]: {"v": step, "n": {"x": rng.randrange(3)}}}}
        for mode, store in buckets.items():
            monkeypatch.setenv("CITYPODS_RECORD_UPDATES", mode)
            state = tmp_path / f"{mode}{lane}"
            if repull:
                _pull(store, state)
            assert _push(store, state, lane, edit) == 1
        assert fetch_remote_records(buckets["0"], SK) == fetch_remote_records(buckets["1"], SK)
    assert any(key.startswith(ru.UPDATES_PREFIX) for key, _s in buckets["1"].puts)
    assert any(key == ru.base_key(SK) for key, _s in buckets["1"].puts[1:])  # it compacted too


def test_a_write_between_the_read_and_the_lock_is_kept(bucket, tmp_path, monkeypatch):
    import contextlib

    from citypods import statesync

    ours, theirs = tmp_path / "ours", tmp_path / "theirs"
    _pull(bucket, ours)
    _pull(bucket, theirs)
    raced = []

    @contextlib.contextmanager
    def lock(storage, src_key, *, log):
        if not raced:  # we have read; now someone else saves before we get the lock
            raced.append(1)
            _push(bucket, theirs, "audio", {"u1": {"audio": {"url": "new"}}})
        yield lambda: None

    monkeypatch.setattr(statesync, "record_write_lock", lock)
    _push(bucket, ours, "transcribe", {"u1": {"transcript": {"key": "k"}}})
    now = fetch_remote_records(bucket, SK)["u1"]
    assert (now["audio"], now["transcript"]) == ({"url": "new"}, {"key": "k"})
    assert _updates(bucket) == [1, 2]


# --- compaction --------------------------------------------------------------------------------


def test_enough_updates_become_a_new_base(bucket, tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "COMPACT_MAX_UPDATES", 3)
    state = tmp_path / "s"
    _pull(bucket, state)
    for n in range(4):
        _push(bucket, state, "transcribe", {f"u{n}": {"transcript": {"key": str(n)}}})
    assert json.loads((bucket.root / ru.base_key(SK)).read_text())[ru.THROUGH_FIELD] == 3
    now = fetch_remote_records(bucket, SK)
    assert [now[f"u{n}"]["transcript"]["key"] for n in range(4)] == ["0", "1", "2", "3"]
    # The next save continues the numbering instead of reusing a number the base contains.
    _push(bucket, state, "transcribe", {"u9": {"transcript": {"key": "9"}}})
    assert _updates(bucket)[-1] == 4
    assert fetch_remote_records(bucket, SK)["u9"]["transcript"] == {"key": "9"}


def test_spent_updates_are_deleted_only_after_the_grace_period(bucket, tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "COMPACT_MAX_UPDATES", 2)
    state = tmp_path / "s"
    _pull(bucket, state)
    for n in range(3):
        _push(bucket, state, "transcribe", {f"u{n}": {"transcript": {"key": str(n)}}})
    assert _updates(bucket) == [1, 2]
    old = time.time() - 3 * 3600
    for seq in (1, 2):
        os.utime(bucket.root / ru.update_key(SK, seq), (old, old))
    for n in range(3, 6):
        _push(bucket, state, "transcribe", {f"u{n}": {"transcript": {"key": str(n)}}})
    assert _updates(bucket) == [3, 4]
    assert sum("transcript" in rec for rec in fetch_remote_records(bucket, SK).values()) == 6


def test_a_worker_whose_uploads_are_billed_never_stores_a_base(bucket, tmp_path, monkeypatch):
    monkeypatch.setattr(ru, "COMPACT_MAX_UPDATES", 1)
    state = tmp_path / "s"
    _pull(bucket, state)
    for n in range(4):
        edit = {f"u{n}": {"transcript": {"key": "k"}}}
        _push(bucket, state, "transcribe", edit, compact=False)
    assert [key for key, _s in bucket.puts] == [ru.update_key(SK, n) for n in (1, 2, 3, 4)]


def test_switched_off_a_save_folds_the_updates_into_the_base(bucket, tmp_path, monkeypatch):
    state = tmp_path / "s"
    _pull(bucket, state)
    _push(bucket, state, "transcribe", {"u1": {"transcript": {"key": "a"}}})
    monkeypatch.setenv("CITYPODS_RECORD_UPDATES", "0")
    _push(bucket, state, "transcribe", {"u2": {"transcript": {"key": "b"}}})
    base = json.loads((bucket.root / ru.base_key(SK)).read_text())
    assert base[ru.THROUGH_FIELD] == 1
    assert {u for u, r in base["episodes"].items() if r.get("transcript")} == {"u1", "u2"}


# --- readers and failures ----------------------------------------------------------------------


def test_a_reader_racing_a_new_base_sees_no_mixture(bucket, tmp_path):
    state = tmp_path / "s"
    _pull(bucket, state)
    _push(bucket, state, "transcribe", {"u1": {"transcript": {"key": "a"}}})

    def compact(key):
        if key == ru.base_key(SK):  # after the reader listed the updates, before it has the base
            bucket.on_get = None
            records = fetch_remote_records(bucket, SK)
            records["u2"]["title"] = "newer"
            ru.put_base(bucket, SK, records, 1)

    bucket.on_get = compact
    now = ru.read_remote(bucket, SK)
    assert now.records["u1"]["transcript"] == {"key": "a"}
    assert (now.records["u2"]["title"], now.through, now.pending) == ("newer", 1, [])


def test_a_missing_update_is_unreadable_not_ignored(bucket, tmp_path):
    state = tmp_path / "s"
    _pull(bucket, state)
    for n in range(3):
        _push(bucket, state, "transcribe", {f"u{n}": {"transcript": {"key": "k"}}})
    bucket.delete(ru.update_key(SK, 2))
    assert fetch_remote_records(bucket, SK) is None
    before = list(bucket.puts)
    with pytest.raises(TransientStateSyncError, match="not consecutive"):
        _push(bucket, state, "transcribe", {"u7": {"transcript": {}}}, raise_on_transient=True)
    assert bucket.puts == before


def test_a_changed_cached_base_is_not_trusted(bucket, tmp_path):
    cache = ru.BaseCache(tmp_path / "s")
    ru.read_remote(bucket, SK, cache=cache)
    cache.path(SK).write_text(json.dumps({"episodes": {"wrong": {}}}))
    assert "wrong" not in ru.read_remote(bucket, SK, cache=cache).records


def test_a_failed_listing_fails_the_restore(bucket, tmp_path, monkeypatch):
    from citypods.storage.base import StorageReadUnavailable

    def broken(*_args, **_kwargs):
        raise OSError("listing failed")

    monkeypatch.setattr(ru, "list_updates", broken)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    with pytest.raises(StorageReadUnavailable):
        _pull(bucket, tmp_path / "s")


def test_bulk_state_sync_leaves_updates_alone(bucket, tmp_path):
    state = tmp_path / "s"
    _pull(bucket, state)
    _push(bucket, state, "transcribe", {"u1": {"transcript": {"key": "a"}}})
    old = time.time() - 30 * 86400
    os.utime(bucket.root / ru.update_key(SK, 1), (old, old))
    assert reconcile_state(bucket, state, log=lambda _m: None) == 0
    assert _updates(bucket) == [1]
    assert not [p for p in state.rglob("*") if "record-updates" in str(p)]


def test_an_unscoped_push_names_the_updates_its_copy_contains(bucket, tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    _pull(bucket, first)
    _push(bucket, first, "transcribe", {"u1": {"transcript": {"key": "old"}}})
    records = _pull(bucket, second)
    records["u1"]["transcript"] = {"key": "newer"}
    save_records(second, SK, records)
    push_state(bucket, second, log=lambda _m: None)
    assert fetch_remote_records(bucket, SK)["u1"]["transcript"] == {"key": "newer"}


def test_maintenance_edits_and_whole_replacements_keep_updates(bucket, tmp_path):
    state, baseline = tmp_path / "s", tmp_path / "base"
    _pull(bucket, state)
    snapshot_records(state, [SK], baseline)
    _push(bucket, tmp_path / "s", "transcribe", {"u1": {"transcript": {"key": "a"}}})
    records = load_records(state, SK)
    records["u2"]["title"] = "edited"
    save_records(state, SK, records)
    assert push_record_changes(bucket, state, baseline, [SK], log=lambda _m: None) == 1
    now = fetch_remote_records(bucket, SK)
    assert (now["u1"]["transcript"], now["u2"]["title"]) == ({"key": "a"}, "edited")

    now.pop("u5")
    put_remote_records(bucket, SK, now)
    after = fetch_remote_records(bucket, SK)
    assert "u5" not in after and after["u1"]["transcript"] == {"key": "a"}


def test_switched_off_a_save_that_changes_nothing_still_folds_updates(
    bucket, tmp_path, monkeypatch
):
    state = tmp_path / "s"
    _pull(bucket, state)
    _push(bucket, state, "transcribe", {"u1": {"transcript": {"key": "a"}}})
    before = ru.read_remote(bucket, SK)
    assert before.pending
    monkeypatch.setenv("CITYPODS_RECORD_UPDATES", "0")
    fresh = tmp_path / "fresh"
    _pull(bucket, fresh)
    _push(bucket, fresh, "transcribe", {"u1": {"transcript": {"key": "a"}}})
    after = ru.read_remote(bucket, SK)
    assert not after.pending and after.records == before.records


def test_a_damaged_update_is_unreadable():
    for data in (
        b"junk",
        gzip.compress(b"{}"),
        gzip.compress(b"{"),
        ru.encode_update({}, lane=None)[:-9],
    ):
        with pytest.raises(ru.RecordsUnreadable):
            ru.decode_update(data)
