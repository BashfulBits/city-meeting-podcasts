"""Record handling of the TPU workers: batches, background commits, settlement (review/80)."""

from __future__ import annotations

import pickle
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from citypods import records as records_mod
from citypods import statesync
from citypods.compute import record_commit, tpu_records
from citypods.compute.budget import load_budget_cas, reserve_if_available, settle_reservations
from citypods.compute.external_worker import CompletedClaim, ExternalTranscribeWorker
from citypods.compute.worker_telemetry import append_worker_telemetry, load_worker_telemetry
from citypods.ops.workqueue import WorkItem
from citypods.storage import LocalStorage
from tests._cas_fake import MemCAS

SOURCE = "src"


class _Worker(tpu_records.BackgroundRecords, ExternalTranscribeWorker):
    def _prefetch_stopped(self):
        return super()._prefetch_stopped()


class _Commit:
    def __init__(self, ok=True, done=True):
        self.ok, self.finished = ok, done

    def done(self):
        return self.finished

    def result(self):
        return self.ok


def _item(uid):
    return WorkItem(work_class="transcript-asr", source_key=SOURCE, episode_uid=uid, state="queued")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    records_mod.save_records(tmp_path, SOURCE, {uid: {"v": "old"} for uid in "abcd"})
    w = _Worker.__new__(_Worker)
    w.state_dir, w.storage, w.cities, w.site_config = tmp_path, MemCAS(), [], {}
    w.config = SimpleNamespace(backend="gcp-tpu", work_class="transcript-asr")
    w._pending_transcript_records, w._pending_transcript_since = {}, None
    w._pending_lease_settles, w._claim_owner_by_uid = [], {}
    w.timings = {}
    w._init_records()
    w.launched, w.next = [], []

    def launch(batch):
        w.launched.append({sk: sorted(uids) for sk, uids in batch.items()})
        return w.next.pop(0) if w.next else _Commit()

    w._launch_commit = launch
    w._settle_committed = lambda: w._pending_lease_settles.clear()
    monkeypatch.setattr(tpu_records, "episode_to_record", lambda ep: {"v": ep})
    monkeypatch.setattr(tpu_records, "record_updates_enabled", lambda: True)
    return w


def _queue(worker, uid):
    records = worker._load_source_records(SOURCE)
    worker._queue_transcript_record(_item(uid), "new", records, ref_uid=uid)


def test_a_source_is_read_once_and_keeps_new_records(worker, monkeypatch):
    reads = []
    real = tpu_records.load_records
    monkeypatch.setattr(tpu_records, "load_records", lambda d, sk: reads.append(sk) or real(d, sk))
    _queue(worker, "a")
    _queue(worker, "b")
    records = worker._load_source_records(SOURCE)
    assert reads == [SOURCE]
    assert (records["a"], records.get("c"), records.get("zz")) == ({"v": "new"}, {"v": "old"}, None)


def test_a_full_batch_is_committed_and_the_rest_keeps_collecting(worker, monkeypatch):
    monkeypatch.setattr(tpu_records, "COMMIT_RECORDS", 2)
    running = _Commit(done=False)
    worker.next = [running]
    for uid in "abc":
        _queue(worker, uid)
    assert worker.launched == [{SOURCE: ["a", "b"]}]
    _queue(worker, "d")  # full again, but the first commit is still running
    assert len(worker.launched) == 1
    running.finished = True
    worker._flush_pending_transcripts()
    assert worker.launched[1:] == [{SOURCE: ["c", "d"]}]
    assert worker._pending_transcript_records == {}


def test_a_failed_commit_is_tried_again_with_newer_records(worker, monkeypatch):
    monkeypatch.setattr(tpu_records, "COMMIT_RECORDS", 1)
    worker.next = [_Commit(ok=False)]
    _queue(worker, "a")
    worker._flush_pending_transcripts()
    assert worker.launched == [{SOURCE: ["a"]}] * 2
    worker.next = [_Commit(ok=False), _Commit(ok=False)]
    _queue(worker, "b")
    with pytest.raises(statesync.TransientStateSyncError):
        worker._flush_pending_transcripts()
    worker._flush_pending_transcripts(raise_on_transient=False)


def test_a_commit_that_cannot_start_keeps_its_records(worker, monkeypatch):
    monkeypatch.setattr(tpu_records, "COMMIT_RECORDS", 1)
    launch = worker._launch_commit

    def refuse(_batch):
        raise OSError("cannot start a process")

    worker._launch_commit = refuse
    _queue(worker, "a")  # does not raise
    worker._launch_commit = launch
    worker._flush_pending_transcripts()
    assert worker.launched == [{SOURCE: ["a"]}]


def test_reports_wait_for_unfinished_work_and_get_its_result(worker, monkeypatch):
    from citypods.compute import worker_telemetry

    sent = []
    monkeypatch.setattr(
        worker_telemetry, "append_worker_telemetry", lambda _storage, *rows: sent.extend(rows)
    )
    row = {"source_key": SOURCE, "elapsed_seconds": 0.1, "outcome": "success"}
    worker._telemetry = [{**row, "episode_uid": uid} for uid in "ab"]
    worker._unfinished = lambda: {(SOURCE, "a")}
    worker._send_telemetry()
    worker._unfinished = set
    worker._correct_claim(_item("a"), seconds=42.0, outcome="deferred")
    worker._send_telemetry()
    worker._background.shutdown(wait=True)
    assert [(s["episode_uid"], s["elapsed_seconds"], s["outcome"]) for s in sent] == [
        ("b", 0.1, "success"),
        ("a", 42.0, "deferred"),
    ]


@pytest.mark.parametrize(("enabled", "age", "commits"), [(True, 30, 1), (False, 30, 0)])
def test_whole_file_commits_wait_longer(worker, monkeypatch, enabled, age, commits):
    monkeypatch.setattr(tpu_records, "record_updates_enabled", lambda: enabled)
    _queue(worker, "a")
    worker._pending_transcript_since -= age * 60
    _queue(worker, "b")
    assert len(worker.launched) == commits


def test_finished_items_leave_the_queue(worker, monkeypatch):
    reads = []
    monkeypatch.setattr(
        ExternalTranscribeWorker,
        "_manifest",
        lambda self: reads.append(1) or [_item("a"), _item("b")],
    )
    assert len(worker._manifest()) == 2
    _queue(worker, "a")
    assert [i.episode_uid for i in worker._manifest()] == ["b"]
    assert reads == [1]


def test_large_state_is_read_in_another_process(worker, monkeypatch):
    monkeypatch.setattr(tpu_records, "_SEPARATE_PROCESS_BYTES", 0)
    assert worker._manifest() == []  # no cities and no saved work list


def test_read_queue_packs_only_queued_records(tmp_path, monkeypatch):
    records_mod.save_records(tmp_path, SOURCE, {uid: {"v": uid} for uid in "ab"})
    other = WorkItem(work_class="audio", source_key=SOURCE, episode_uid="b", state="queued")
    monkeypatch.setattr(
        tpu_records,
        "rebuild_manifest_from_state",
        lambda *a, keep, **k: list(filter(keep, [_item("a"), other])),
    )
    items, packed = tpu_records.read_queue([], {}, tmp_path, "transcript-asr")
    assert [i.episode_uid for i in items] == ["a"]
    assert packed == {SOURCE: {"a": b'{"v":"a"}'}}


def test_claiming_stops_before_the_deadline(monkeypatch):
    class Base:
        def _prefetch_stopped(self):
            return False

    class Stopper(tpu_records.BackgroundRecords, Base):
        pass

    stopper = Stopper()
    monkeypatch.delenv(tpu_records.DEADLINE_ENV, raising=False)
    assert not stopper._prefetch_stopped()
    for minutes, stopped in ((5, True), (30, False)):
        at = datetime.now(UTC) + timedelta(minutes=minutes)
        monkeypatch.setenv(tpu_records.DEADLINE_ENV, at.isoformat())
        assert stopper._prefetch_stopped() is stopped


def test_a_commit_settles_its_claims_budget_then_leases(worker, monkeypatch):
    del worker._settle_committed  # the real one
    order = []
    monkeypatch.setattr(
        tpu_records,
        "settle_reservations",
        lambda s, b, rows: order.append([r["owner"] for r in rows]),
    )
    worker._settle_claim_lease = lambda sk, uid: order.append(uid)
    worker._budget_policy = lambda *a: SimpleNamespace(budget=None)
    worker._budget_cycle_key = lambda policy: "cycle"
    worker._estimated_dollars_per_runtime_second = lambda policy: 1.0
    worker._runtime_estimate_key = lambda item, metadata: "key"
    worker._audio_seconds = lambda item, metadata: 60.0
    for uid in "ab":
        worker._after_claim(CompletedClaim(uid.upper(), _item(uid), {}, "success", False, 5.0, 5.0))
    worker._correct_claim(_item("a"), seconds=15.0)
    assert worker._claim_seconds == 20.0
    worker._pending_lease_settles = [(SOURCE, "a")]
    worker._settle_committed()
    worker._background.shutdown(wait=True)
    assert order == [["A"], "a"]
    assert list(worker._claims) == [(SOURCE, "b")]


def test_many_reservations_settle_in_one_write():
    storage = MemCAS()
    for owner in ("a", "b"):
        assert reserve_if_available(
            storage, owner, "gcp-tpu", est=1.0, cap=10.0, max_inflight=5, cycle="c"
        )
    writes = storage.class_a
    rows = [{"owner": o, "actual": 0.25, "cycle": "c"} for o in ("a", "b", "gone")]
    settle_reservations(storage, "gcp-tpu", rows)
    assert storage.class_a == writes + 1
    ledger = load_budget_cas(storage)[0].backends["gcp-tpu"]
    assert ledger.used_units == pytest.approx(0.5) and not ledger.inflight


def test_many_telemetry_samples_are_one_write():
    storage = MemCAS()
    assert append_worker_telemetry(storage, {"n": 1}, {"n": 2})
    assert storage.class_a == 1
    assert [s["n"] for s in load_worker_telemetry(storage)["samples"]] == [1, 2]


@pytest.mark.parametrize("updates", ["0", "1"])
def test_commit_job_merges_only_its_records(tmp_path, monkeypatch, updates):
    monkeypatch.setenv("CITYPODS_RECORD_UPDATES", updates)
    storage = LocalStorage(tmp_path / "remote", "https://x.invalid")
    block = {"key": "k", "pipeline_version": "4"}
    stored = {uid: {"uid": uid, "title": uid} for uid in "ab"}
    statesync.put_remote_records(storage, SOURCE, stored)

    job = tmp_path / "job"
    job.mkdir()
    batch = {SOURCE: {"a": {"uid": "a", "title": "stale", "diarization": block}}}
    record_commit.write_job(job, batch, lane="diarize-engine", base_cache_dir=tmp_path / "state")
    assert record_commit.run_job(job, storage)

    records = statesync.fetch_remote_records(storage, SOURCE)
    assert records["a"]["diarization"] == block
    assert records["b"] == stored["b"]


def test_settled_spending_reaches_the_run_log(worker, monkeypatch):
    from citypods.compute import tpu_runs

    row = tpu_runs.TpuRun("r1", "vm", "z", "sha", datetime.now(UTC).isoformat())
    add = {"r1": row}
    tpu_runs.mutate_runs(worker.storage, lambda rows: rows.update(add), now=datetime.now(UTC))
    monkeypatch.setenv("CITYPODS_TPU_RUN_ID", "r1")
    worker._report_charged(0.25)
    worker._report_charged(0.25)
    assert tpu_runs.load_runs(worker.storage)[0]["r1"].running_dollars == 0.5
    monkeypatch.setenv("CITYPODS_TPU_RUN_ID", "someone-else")
    worker._report_charged(0.25)


def test_a_busy_ledger_is_not_a_refusal(worker, monkeypatch):
    from citypods.compute import budget
    from citypods.storage import CASConflict

    monkeypatch.setattr(budget.time, "sleep", lambda _s: None)
    lost = [CASConflict("x")] * 20
    put = worker.storage.put_cas

    def contended(*args, **kwargs):
        if lost:
            raise lost.pop()
        return put(*args, **kwargs)

    worker.storage.put_cas = contended
    request = {"est": 1.0, "cap": 10.0, "max_inflight": 5, "sleep": lambda _s: None}
    assert worker._reserve_budget("a", **request)
    assert not worker._reserve_budget("b", **{**request, "cap": 0.5})


def test_spooled_records_live_on_disk_and_read_back(tmp_path, monkeypatch):
    records_mod.save_records(tmp_path / "state", SOURCE, {uid: {"v": uid} for uid in "ab"})
    monkeypatch.setattr(
        tpu_records, "rebuild_manifest_from_state", lambda *a, keep, **k: [_item("a")]
    )
    _items, packed = tpu_records.read_queue(
        [], {}, tmp_path / "state", "transcript-asr", tmp_path / "spool"
    )
    held = tpu_records.PackedRecords(packed[SOURCE])

    assert held.get("a") == {"v": "a"} and "a" in held and len(held) == 1
    assert dict(pickle.loads(pickle.dumps(packed[SOURCE]))) == {"a": b'{"v":"a"}'}
    with pytest.raises(KeyError):
        del packed[SOURCE]["missing"]
    assert held.get("b") is None and "b" not in held
    held["b"] = {"v": "new"}
    assert held["b"] == {"v": "new"} and len(held) == 2
    assert [p.parent.name for p in (tmp_path / "spool").rglob("*") if p.is_file()] == [SOURCE] * 2
