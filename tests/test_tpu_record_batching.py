from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from citypods import records as records_mod
from citypods.compute import external_worker as ew
from citypods.compute import tpu_asr_worker as tw

SOURCE = "src"


@pytest.fixture
def worker(tmp_path, monkeypatch):
    records_mod.save_records(tmp_path, SOURCE, {uid: {"v": "old"} for uid in "abc"})
    w = tw.ExternalTpuAsrWorker.__new__(tw.ExternalTpuAsrWorker)
    w.state_dir = tmp_path
    w.storage = object()
    w.config = SimpleNamespace(backend="gcp-tpu", work_class="transcript-asr")
    w._record_cache, w._record_lock, w._unsaved_sources = {}, threading.Lock(), set()
    w._pending_transcript_records, w._pending_transcript_since = {}, None
    w._pending_lease_settles = []
    w.pushed = []

    def push(storage, state_dir, source_keys, **kwargs):
        w.pushed.append({sk: records_mod.load_records(state_dir, sk) for sk in source_keys})
        return len(source_keys)

    monkeypatch.setattr(ew, "push_records_merged", push)
    monkeypatch.setattr(ew, "protected_blocks_for_lane", lambda lane: frozenset())
    monkeypatch.setattr(ew, "episode_to_record", lambda ep: {"v": ep})
    return w


def _queue(worker, uid):
    records = worker._load_source_records(SOURCE)
    item = SimpleNamespace(source_key=SOURCE, episode_uid=uid)
    worker._queue_transcript_record(item, "new", records, ref_uid=uid)


def test_records_are_read_once_and_not_written_until_the_commit(worker, monkeypatch):
    reads: list[str] = []
    real = ew.load_records
    monkeypatch.setattr(ew, "load_records", lambda d, sk: reads.append(sk) or real(d, sk))

    _queue(worker, "a")
    _queue(worker, "b")

    assert reads == [SOURCE]
    assert records_mod.load_records(worker.state_dir, SOURCE)["a"] == {"v": "old"}
    worker._flush_pending_transcripts()
    (pushed,) = worker.pushed
    assert pushed[SOURCE] == {"a": {"v": "new"}, "b": {"v": "new"}, "c": {"v": "old"}}


def test_pending_records_survive_the_file_being_rewritten(worker):
    _queue(worker, "a")
    worker._write_pending_records(set(worker._unsaved_sources))
    # Committing another item alone merges the stored version of "a" back into the file.
    records_mod.save_records(worker.state_dir, SOURCE, {uid: {"v": "old"} for uid in "abc"})

    assert worker._load_source_records(SOURCE)["a"] == {"v": "new"}
    worker._flush_pending_transcripts()
    assert worker.pushed[0][SOURCE]["a"] == {"v": "new"}


def test_commits_once_per_full_batch(worker, monkeypatch):
    monkeypatch.setattr(tw, "RECORD_BATCH_ITEMS", 3)
    for uid in "ab":
        _queue(worker, uid)
    assert not worker.pushed
    _queue(worker, "c")
    assert len(worker.pushed) == 1


def test_a_run_longer_than_the_shared_age_bound_is_one_commit(worker, monkeypatch):
    _queue(worker, "a")
    worker._pending_transcript_since -= 95 * 60
    _queue(worker, "b")
    assert not worker.pushed
    worker._pending_transcript_since -= tw.RECORD_BATCH_SECONDS
    _queue(worker, "c")
    assert len(worker.pushed) == 1


def test_other_workers_still_commit_in_small_batches():
    assert ew.ExternalTranscribeWorker.__new__(ew.ExternalTranscribeWorker)._batch_max_items() == 5
    assert tw.RECORD_BATCH_ITEMS == 128
