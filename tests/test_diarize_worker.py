"""ExternalDiarizeWorker: adopt-or-compute against the private store (review/76 §6.2)."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

import citypods.compute.diarize_worker as dw
import citypods.compute.external_worker as ew
from citypods.compute import tpu_records
from citypods.compute.diarize_worker import EngineResult, ExternalDiarizeWorker
from citypods.compute.external_worker import ExternalWorkerConfig
from citypods.diarize_engine import engine_done
from citypods.models import Episode
from citypods.ops.workqueue import BUCKET_FEED_VISIBLE, WorkItem
from citypods.records import protected_blocks_for_lane
from citypods.stages import DIARIZE_PIPELINE_VERSION
from citypods.storage import LocalStorage


@pytest.fixture(autouse=True)
def _serial_by_default(monkeypatch):
    """The overlap features default on; most tests here exercise the serial path directly."""
    for name in (
        "OUT_OF_ORDER",
        "ASYNC_UPLOAD",
        "OVERLAP_CLUSTER",
        "ENDGAME_LONGEST_FIRST",
    ):
        monkeypatch.setenv(f"CITYPODS_DIARIZE_{name}", "0")


_TURNS = [{"start": 0.0, "end": 2.0, "cluster": 0}, {"start": 2.0, "end": 4.0, "cluster": 1}]


class _Engine:
    name = "tpu-jax"

    def __init__(self) -> None:
        self.calls = 0

    def diarize(self, audio_path, *, model, embedding_model):
        self.calls += 1
        return EngineResult(turns=[dict(t) for t in _TURNS], sidecar=b"npz-bytes")


def _item() -> WorkItem:
    return WorkItem(
        source_key="src",
        episode_uid="u1",
        work_class="transcript-diarize",
        state="queued",
        priority_bucket=BUCKET_FEED_VISIBLE,
    )


def _setup(tmp_path, monkeypatch, engine):
    private = LocalStorage(tmp_path / "private", "https://private.invalid")
    worker = ExternalDiarizeWorker(
        config=ExternalWorkerConfig(
            backend="gcp-tpu",
            owner="gcp-tpu:test",
            max_claims=1,
            work_class="transcript-diarize",
        ),
        site_config={"defaults": {}},
        cities=[],
        state_dir=tmp_path,
        storage=object(),
        engine=engine,
        private_storage=private,
    )
    ep = Episode(
        guid="g1",
        uid="u1",
        title="M",
        published=datetime(2026, 5, 20, tzinfo=UTC),
        video_url="https://src/x.m3u8",
        media_kind="hls",
        body="City Council",
        hosted_audio_url="https://audio/a.m4a",
    )
    records: dict = {}
    monkeypatch.setattr(worker, "_episode_for", lambda item: (SimpleNamespace(), ep, records))
    monkeypatch.setattr(dw, "_download_audio_file", lambda *a, **k: None)
    monkeypatch.setattr(ew, "save_records", lambda *a, **k: None)
    pushes: list = []

    def _launch(batch):
        pushes.append({"lane": worker._record_lane, "records": batch})
        return SimpleNamespace(done=lambda: True, result=lambda: True)

    monkeypatch.setattr(worker, "_launch_commit", _launch)
    return worker, ep, records, pushes, private


def test_fresh_diarization_uploads_privately_and_commits_the_record(tmp_path, monkeypatch):
    engine = _Engine()
    worker, ep, records, pushes, private = _setup(tmp_path, monkeypatch, engine)

    adopted = worker._run_item(_item(), ew.ResourceTracker())
    worker._flush_pending_transcripts()

    assert adopted is False and engine.calls == 1
    block = ep.diarization
    assert block["engine"] == "tpu-jax" and block["pipeline_version"] == DIARIZE_PIPELINE_VERSION
    assert private.exists(block["key"]) and private.exists(block["sidecar"])
    assert engine_done(records["u1"], DIARIZE_PIPELINE_VERSION)
    assert [p["lane"] for p in pushes] == ["diarize-engine"]
    assert pushes[0]["records"] == {"src": {"u1": records["u1"]}}
    assert "diarization" not in protected_blocks_for_lane("diarize-engine")  # the lane owns it


def test_existing_artifact_is_adopted_without_running_the_engine(tmp_path, monkeypatch):
    first = _Engine()
    worker, ep, _records, _pushes, _private = _setup(tmp_path, monkeypatch, first)
    worker._run_item(_item(), ew.ResourceTracker())
    ep.diarization = {}

    second = _Engine()
    worker.engine = second  # a different worker, same private store and audio
    adopted = worker._run_item(_item(), ew.ResourceTracker())

    assert adopted is True and second.calls == 0
    assert ep.diarization["key"]


def test_other_engines_artifact_is_adopted(tmp_path, monkeypatch):
    sherpa = _Engine()
    sherpa.name = "sherpa-onnx"
    worker, ep, _r, _p, _s = _setup(tmp_path, monkeypatch, sherpa)
    worker._run_item(_item(), ew.ResourceTracker())

    tpu = _Engine()
    worker.engine = tpu
    assert worker._run_item(_item(), ew.ResourceTracker()) is True
    assert tpu.calls == 0 and ep.diarization["engine"] == "sherpa-onnx"


def test_lease_namespace_is_separate_from_transcription(tmp_path, monkeypatch):
    worker, *_ = _setup(tmp_path, monkeypatch, _Engine())
    assert worker._lease_sk("src") == "src@diarize"
    assert (
        ew.ExternalTranscribeWorker._lease_sk(
            SimpleNamespace(config=SimpleNamespace(work_class="transcript-asr")), "src"
        )
        == "src"
    )


def test_worker_requires_the_private_store(tmp_path):
    with pytest.raises(RuntimeError, match="private store"):
        ExternalDiarizeWorker(
            config=ExternalWorkerConfig(
                backend="gcp-tpu", owner="o", max_claims=1, work_class="transcript-diarize"
            ),
            site_config={"defaults": {}},
            cities=[],
            state_dir=tmp_path,
            storage=object(),
            engine=_Engine(),
            private_storage=None,
        )


@pytest.mark.parametrize("use_lease_index", [True, False])
def test_reconcile_compute_handles_diarize_leases(tmp_path, use_lease_index):
    from datetime import UTC, datetime, timedelta

    from citypods.compute.dispatch import reconcile_compute
    from citypods.ops import work_leases as wl
    from citypods.ops.workqueue import WorkItem, save_manifest
    from tests._cas_fake import MemCAS

    storage = MemCAS()
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    save_manifest(
        tmp_path,
        [
            WorkItem(
                work_class="transcript-diarize",
                source_key="src",
                episode_uid="done-ep",
                state="done",
            ),
            WorkItem(
                work_class="transcript-diarize",
                source_key="src",
                episode_uid="exp-ep",
                state="queued",
            ),
            WorkItem(
                work_class="transcript-diarize",
                source_key="src",
                episode_uid="live-ep",
                state="queued",
            ),
        ],
    )
    diar_sk = wl.lease_source_key("src", "transcript-diarize")
    wl.claim(
        storage,
        diar_sk,
        "done-ep",
        owner="gcp-tpu:w1",
        ttl_seconds=600,
        now=now - timedelta(minutes=2),
        pipeline_version="diarize:4",
        update_index=True,
    )
    wl.claim(
        storage,
        diar_sk,
        "exp-ep",
        owner="gcp-tpu:w1",
        ttl_seconds=60,
        now=now - timedelta(minutes=5),
        pipeline_version="diarize:4",
        update_index=True,
    )
    wl.claim(
        storage,
        diar_sk,
        "live-ep",
        owner="gcp-tpu:w1",
        ttl_seconds=600,
        now=now - timedelta(minutes=1),
        pipeline_version="diarize:4",
        update_index=True,
    )

    summary = reconcile_compute(
        tmp_path, storage, now=now, sweep_work_leases=True, use_lease_index=use_lease_index
    )

    assert summary["leases"]["requeued"] == 1
    assert summary["leases"]["in_flight"] == 1
    assert wl.read_lease(storage, diar_sk, "exp-ep")[0].state == "queued"
    assert wl.read_lease(storage, diar_sk, "live-ep")[0].state == "leased"
    if use_lease_index:
        assert summary["leases"]["completed"] == 1
        assert wl.read_lease(storage, diar_sk, "done-ep")[0].state == "done"


def test_gcp_tpu_policy_shares_campaign_cap_with_gcp_batch():
    from citypods.compute.policy import backend_policy
    from citypods.config import load_site_config

    site_config = load_site_config("config/site_config.yml")
    batch = backend_policy(site_config, "gcp-batch", work_class="transcript-asr")
    tpu = backend_policy(site_config, "gcp-tpu", work_class="transcript-diarize")

    assert batch.budget.campaign == "gcp-credit-2026-12"
    assert tpu.budget.campaign == "gcp-credit-2026-12"
    assert batch.budget.monthly_dollars + tpu.budget.monthly_dollars <= 250.0


# --- prefetch: fetch/decode upcoming items while the current one is on the chip ----------------


class _PreparingEngine(_Engine):
    def __init__(self) -> None:
        super().__init__()
        self.seen_prepared: list = []

    def prepare(self, audio_path):
        return f"pcm:{audio_path.read_bytes().decode()}"

    def diarize(self, audio_path, *, model, embedding_model, prepared=None):
        self.seen_prepared.append(prepared)
        return super().diarize(audio_path, model=model, embedding_model=embedding_model)


def _prefetch_setup(tmp_path, monkeypatch, engine, uids, *, depth=2):
    monkeypatch.setenv("CITYPODS_DIARIZE_PREFETCH", str(depth))
    worker, _ep, records, _pushes, private = _setup(tmp_path, monkeypatch, engine)
    eps = {
        u: Episode(
            guid=u,
            uid=u,
            title="M",
            published=datetime(2026, 5, 20, tzinfo=UTC),
            video_url=f"https://src/{u}.m3u8",
            media_kind="hls",
            body="City Council",
            hosted_audio_url=f"https://audio/{u}.m4a",
        )
        for u in uids
    }
    monkeypatch.setattr(
        worker, "_episode_for", lambda item: (SimpleNamespace(), eps[item.episode_uid], records)
    )
    fetched: list[str] = []

    def _download(url, path):
        name = url.rsplit("/", 1)[1]
        fetched.append(name)
        path.write_bytes(name.encode())

    monkeypatch.setattr(dw, "_download_audio_file", _download)
    items = [
        WorkItem(
            source_key="src",
            episode_uid=u,
            work_class="transcript-diarize",
            state="queued",
            priority_bucket=BUCKET_FEED_VISIBLE,
        )
        for u in uids
    ]
    return worker, items, fetched


def _wait_prefetch(worker):
    for fut in list(worker._prefetch_futures.values()):
        fut.result()


def test_prefetch_runs_ahead_and_the_engine_receives_the_decoded_audio(tmp_path, monkeypatch):
    engine = _PreparingEngine()
    worker, items, fetched = _prefetch_setup(
        tmp_path, monkeypatch, engine, ["u1", "u2", "u3"], depth=2
    )
    plan = worker._ordered(items)
    _wait_prefetch(worker)
    assert sorted(fetched) == ["u1.m4a", "u2.m4a"]  # depth 2: the third is not fetched yet

    first = next(plan)  # the window slides past u1 and queues u3
    worker._run_item(first, ew.ResourceTracker())  # takes u1's audio
    _wait_prefetch(worker)
    assert engine.seen_prepared == ["pcm:u1.m4a"]
    assert sorted(fetched) == ["u1.m4a", "u2.m4a", "u3.m4a"]

    worker.close()
    assert worker._prefetch_dir is None


def test_prefetch_skips_items_that_will_be_adopted(tmp_path, monkeypatch):
    engine = _PreparingEngine()
    worker, items, fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1", "u2"], depth=2)
    worker._run_item(items[0], ew.ResourceTracker())  # u1 now has a stored artifact
    fetched.clear()
    worker._ordered(items)
    _wait_prefetch(worker)
    assert fetched == ["u2.m4a"]
    worker.close()


def test_failed_prefetch_falls_back_to_an_inline_fetch(tmp_path, monkeypatch):
    engine = _PreparingEngine()
    worker, items, _fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1"], depth=1)
    real = dw._download_audio_file
    calls = {"n": 0}

    def flaky(url, path):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("cdn hiccup")
        real(url, path)

    monkeypatch.setattr(dw, "_download_audio_file", flaky)
    first = next(worker._ordered(items))
    worker._run_item(first, ew.ResourceTracker())
    assert engine.calls == 1 and calls["n"] == 2
    worker.close()


def test_prefetch_disabled_with_depth_zero(tmp_path, monkeypatch):
    engine = _PreparingEngine()
    worker, items, fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1", "u2"], depth=0)
    worker._ordered(items)
    assert worker._prefetch_futures == {} and fetched == []
    worker._run_item(items[0], ew.ResourceTracker())
    assert fetched == ["u1.m4a"] and engine.seen_prepared == [None]
    worker.close()


def test_prefetch_is_bounded_by_decoded_memory_not_just_count(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_PREFETCH_GB", "1")  # ~1 GB: ~4.6 audio-hours of PCM
    engine = _PreparingEngine()
    worker, items, fetched = _prefetch_setup(
        tmp_path, monkeypatch, engine, ["big", "u2", "u3"], depth=8
    )
    hours = {"big": 12.0, "u2": 0.3, "u3": 0.3}
    monkeypatch.setattr(
        worker, "_audio_seconds", lambda it, metadata=None: hours[it.episode_uid] * 3600
    )
    plan = worker._ordered(items)
    _wait_prefetch(worker)
    # The 12 h item alone exceeds the budget but is always let through; nothing queues behind it.
    assert fetched == ["big.m4a"]
    first = next(plan)
    _wait_prefetch(worker)
    assert fetched == ["big.m4a"]  # still held, so still nothing behind it
    worker._run_item(first, ew.ResourceTracker())  # releases its budget, queues the next two
    _wait_prefetch(worker)
    assert sorted(fetched) == ["big.m4a", "u2.m4a", "u3.m4a"]
    worker.close()


# --- out-of-order consumption (review/72 §14.2 item 5) ------------------------------------------


def _gated_download(monkeypatch, worker, gates):
    """Downloads that block until their gate event is set (to control which item is ready)."""
    import threading

    started: list[str] = []

    def _download(url, path):
        name = url.rsplit("/", 1)[1].removesuffix(".m4a")
        started.append(name)
        gates.setdefault(name, threading.Event()).wait(5)
        path.write_bytes(name.encode())

    monkeypatch.setattr(dw, "_download_audio_file", _download)
    return started


def test_out_of_order_runs_a_ready_item_while_the_head_is_still_decoding(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("CITYPODS_DIARIZE_OUT_OF_ORDER", "1")
    engine = _PreparingEngine()
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, engine, ["slow", "fast1", "fast2"], depth=3
    )
    gates = {"slow": threading.Event(), "fast1": threading.Event(), "fast2": threading.Event()}
    _gated_download(monkeypatch, worker, gates)
    plan = worker._ordered(items)
    gates["fast1"].set()
    gates["fast2"].set()
    worker._prefetch_futures[("src", "fast1")].result()
    worker._prefetch_futures[("src", "fast2")].result()
    order = []
    first = next(plan)
    order.append(first.episode_uid)
    worker._run_item(first, ew.ResourceTracker())
    second = next(plan)
    order.append(second.episode_uid)
    worker._run_item(second, ew.ResourceTracker())
    gates["slow"].set()  # the head finishes later; it is still run, and last
    third = next(plan)
    order.append(third.episode_uid)
    worker._run_item(third, ew.ResourceTracker())
    assert order == ["fast1", "fast2", "slow"]
    assert next(plan, None) is None
    worker.close()


def test_in_order_when_switched_off_waits_for_the_head(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("CITYPODS_DIARIZE_OUT_OF_ORDER", "0")
    engine = _PreparingEngine()
    worker, items, _fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["a", "b"], depth=2)
    gates = {"a": threading.Event(), "b": threading.Event()}
    gates["b"].set()
    gates["a"].set()
    _gated_download(monkeypatch, worker, gates)
    plan = worker._ordered(items)
    assert [next(plan).episode_uid, next(plan).episode_uid] == ["a", "b"]
    worker.close()


def test_a_lost_claim_releases_its_prefetch_and_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_OUT_OF_ORDER", "1")
    engine = _PreparingEngine()
    worker, items, fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1", "u2"], depth=2)
    plan = worker._ordered(items)
    _wait_prefetch(worker)
    next(plan)  # the loop is handed u1 but never runs it (another worker holds the lease)
    next(plan)  # asking for the next item releases u1's prefetched audio and budget
    assert ("src", "u1") not in worker._prefetch_futures
    assert ("src", "u1") not in worker._prefetch_bytes
    worker.close()


# --- deferred completion: async upload and overlapped host phase (items 2 and 3) -----------------


class _SplitEngine(_PreparingEngine):
    """An engine with the begin/finish split; records which thread ran each phase."""

    def __init__(self) -> None:
        super().__init__()
        import threading

        self.main = threading.get_ident()
        self.phases: list[tuple[str, bool]] = []

    def begin(self, audio_path, *, model, embedding_model, prepared=None):
        import threading

        self.phases.append(("begin", threading.get_ident() == self.main))
        return {"prepared": prepared}

    def finish(self, state):
        import threading

        self.phases.append(("finish", threading.get_ident() == self.main))
        return EngineResult(turns=[dict(t) for t in _TURNS], sidecar=b"npz-bytes")


def test_async_upload_queues_the_record_only_after_the_upload_lands(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    engine = _PreparingEngine()
    worker, items, _fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1"], depth=0)
    import threading

    gate = threading.Event()
    real_put = worker.store.put

    def slow_put(*a, **k):
        gate.wait(5)
        return real_put(*a, **k)

    monkeypatch.setattr(worker.store, "put", slow_put)
    assert worker._run_item(items[0], ew.ResourceTracker()) is False
    assert worker._pending_transcript_records == {}  # nothing queued while the upload is open
    gate.set()
    worker._drain_deferred(block=True)
    assert "u1" in worker._pending_transcript_records["src"]
    worker.close()


def test_overlap_runs_the_chip_and_host_phases_off_the_claim_thread(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_OVERLAP_CLUSTER", "1")
    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    engine = _SplitEngine()
    worker, items, _fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1"], depth=0)
    worker._run_item(items[0], ew.ResourceTracker())
    worker._drain_deferred(block=True)
    assert engine.phases == [("begin", False), ("finish", False)]
    block = worker._pending_transcript_records["src"]["u1"]["diarization"]
    assert block["engine"] == "tpu-jax"
    worker.close()


def _failing_worker(tmp_path, monkeypatch, error, uids=("u1",)):
    from citypods.compute import deferred_work

    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), list(uids), depth=0
    )
    calls = {"abandon": [], "release": []}
    monkeypatch.setattr(
        deferred_work.work_leases, "abandon", lambda *a, **k: calls["abandon"].append(k["owner"])
    )
    monkeypatch.setattr(
        deferred_work.work_leases,
        "release",
        lambda *a, **k: calls["release"].append((k["owner"], k["state"])),
    )

    def boom(*a, **k):
        raise error

    monkeypatch.setattr(worker.store, "put", boom)
    for i, it in enumerate(items):
        worker._claim_owner_by_uid[(it.source_key, it.episode_uid)] = f"owner:{i}"
    return worker, items, calls


def test_a_terminal_deferred_failure_releases_the_lease_failed_and_is_counted(
    tmp_path, monkeypatch
):
    worker, items, calls = _failing_worker(tmp_path, monkeypatch, ValueError("bad audio"))
    worker._run_item(items[0], ew.ResourceTracker())
    worker._drain_deferred(block=True)
    assert calls == {"abandon": [], "release": [("owner:0", "failed")]}
    assert worker._pending_transcript_records == {}
    assert (worker._deferred_failed, worker._deferred_requeued) == (1, 0)
    worker.close()


def test_a_storage_deferred_failure_requeues_and_repeats_abort_the_run(tmp_path, monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    worker, items, calls = _failing_worker(
        tmp_path,
        monkeypatch,
        EndpointConnectionError(endpoint_url="https://b2"),
        uids=("u1", "u2", "u3", "u4"),
    )
    plan = worker._ordered(items)
    for it in list(plan)[:3]:  # the third consecutive storage failure trips the abort
        worker._run_item(it, ew.ResourceTracker())
        worker._drain_deferred(block=True)
    assert calls["abandon"] == ["owner:0", "owner:1", "owner:2"] and calls["release"] == []
    assert (worker._deferred_failed, worker._deferred_requeued) == (0, 3)
    assert worker._abort_reason == "3 consecutive storage failures"
    assert next(worker._ordered(items), None) is None  # the loop stops handing out work
    worker.close()


def test_a_lease_that_cannot_be_returned_is_left_to_expire(tmp_path, monkeypatch):
    from botocore.exceptions import EndpointConnectionError

    from citypods.compute import deferred_work

    down = EndpointConnectionError(endpoint_url="https://b2")
    worker, items, _calls = _failing_worker(tmp_path, monkeypatch, down)

    def refuse(*a, **k):
        raise down

    monkeypatch.setattr(deferred_work.work_leases, "abandon", refuse)
    worker._run_item(items[0], ew.ResourceTracker())
    worker._drain_deferred(block=True)  # does not raise
    assert (worker._deferred_failed, worker._deferred_requeued) == (0, 1)
    worker.close()


def test_one_record_that_cannot_be_queued_does_not_lose_the_others(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["u1", "u2"], depth=0
    )
    gate, real_put = threading.Event(), worker.store.put
    monkeypatch.setattr(worker.store, "put", lambda *a, **k: gate.wait(5) and real_put(*a, **k))
    for it in items:
        worker._run_item(it, ew.ResourceTracker())
    assert len(worker._deferred) == 2

    def broken(_result):
        raise OSError("no memory for the save process")

    worker._deferred[0].commit = broken
    kept = worker._deferred[1].item.episode_uid
    gate.set()
    worker._drain_deferred(block=True)
    assert list(worker._pending_transcript_records["src"]) == [kept]
    assert worker._deferred == [] and worker._deferred_requeued == 1
    worker.close()


def test_a_success_resets_the_storage_failure_streak(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["u1"], depth=0
    )
    worker._deferred_storage_streak = 2
    worker._run_item(items[0], ew.ResourceTracker())
    worker._drain_deferred(block=True)
    assert worker._deferred_storage_streak == 0
    worker.close()


def test_run_moves_failed_deferred_items_out_of_completed(tmp_path, monkeypatch):
    worker, _items, _calls = _failing_worker(tmp_path, monkeypatch, ValueError("x"))
    worker._deferred_failed, worker._deferred_requeued = 2, 1
    worker._abort_reason = "3 consecutive storage failures"
    summary = ew.ExternalWorkerSummary(backend="gcp-tpu", owner="o", completed=10, failed=1)
    monkeypatch.setattr(ew.ExternalTranscribeWorker, "run", lambda self: summary)
    out = worker.run()
    assert (out.completed, out.failed, out.deferred) == (7, 3, 1)
    assert out.aborted == "3 consecutive storage failures"


def test_deferred_items_are_bounded_by_decoded_bytes_not_just_count(tmp_path, monkeypatch):
    import threading

    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    monkeypatch.setenv("CITYPODS_DIARIZE_FINISH_GB", "0.3")  # one 1 h recording is ~0.23 GB
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["u1", "u2"], depth=0
    )
    monkeypatch.setattr(worker, "_audio_seconds", lambda it, metadata=None: 3600.0)
    gate = threading.Event()
    real_put = worker.store.put
    monkeypatch.setattr(worker.store, "put", lambda *a, **k: (gate.wait(5), real_put(*a, **k))[1])
    worker._run_item(items[0], ew.ResourceTracker())  # defers: its upload is held open
    second = threading.Thread(target=worker._run_item, args=(items[1], ew.ResourceTracker()))
    second.start()
    second.join(0.4)
    assert second.is_alive()  # 2 x 0.23 GB exceeds 0.3 GB, so it waits for the first
    gate.set()
    second.join(5)
    assert not second.is_alive()
    worker.close()


def test_deferred_bytes_count_against_the_prefetch_budget(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_PREFETCH_GB", "1")
    worker, items, fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["u1", "u2", "u3"], depth=3
    )
    monkeypatch.setattr(worker, "_audio_seconds", lambda it, metadata=None: 3600.0)
    from citypods.compute.deferred_work import Deferred

    worker._deferred.append(Deferred(items[0], print, nbytes=900 * 1024**2))
    worker._ordered(items)
    _wait_prefetch(worker)
    assert fetched == ["u1.m4a"]  # 0.9 GB already held by deferred work: one in flight, no more
    worker._deferred.clear()
    worker.close()


def test_end_of_run_flush_waits_for_deferred_items(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    engine = _PreparingEngine()
    worker, items, _fetched = _prefetch_setup(tmp_path, monkeypatch, engine, ["u1"], depth=0)
    worker._run_item(items[0], ew.ResourceTracker())
    seen = []
    launch = worker._launch_commit
    monkeypatch.setattr(worker, "_launch_commit", lambda batch: seen.append(batch) or launch(batch))
    worker._flush_pending_transcripts(raise_on_transient=False)  # no ref_uid: the end-of-run flush
    assert seen and "u1" in seen[0]["src"]
    worker.close()


def test_overlap_features_are_on_by_default(tmp_path, monkeypatch):
    for name in ("OUT_OF_ORDER", "ASYNC_UPLOAD", "OVERLAP_CLUSTER", "ENDGAME_LONGEST_FIRST"):
        monkeypatch.delenv(f"CITYPODS_DIARIZE_{name}")
    worker, _items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["u1"], depth=1
    )
    assert (worker._out_of_order, worker._async_upload, worker._overlap_cluster) == (True,) * 3
    assert worker._endgame is True
    worker.close()


def test_end_game_works_the_longest_ready_item_first(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_OUT_OF_ORDER", "1")
    monkeypatch.setenv("CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST", "1")
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["short", "long", "mid"], depth=3
    )
    hours = {"short": 0.5, "long": 7.0, "mid": 2.0}
    monkeypatch.setattr(
        worker, "_audio_seconds", lambda it, metadata=None: hours[it.episode_uid] * 3600
    )
    plan = worker._ordered(items)
    _wait_prefetch(worker)
    assert [it.episode_uid for it in plan] == ["long", "mid", "short"]
    worker.close()


def test_end_game_ordering_does_not_apply_while_more_work_remains(tmp_path, monkeypatch):
    monkeypatch.setenv("CITYPODS_DIARIZE_OUT_OF_ORDER", "1")
    monkeypatch.setenv("CITYPODS_DIARIZE_ENDGAME_LONGEST_FIRST", "1")
    worker, items, _fetched = _prefetch_setup(
        tmp_path, monkeypatch, _PreparingEngine(), ["short", "long", "later"], depth=2
    )
    hours = {"short": 0.5, "long": 7.0, "later": 1.0}
    monkeypatch.setattr(
        worker, "_audio_seconds", lambda it, metadata=None: hours[it.episode_uid] * 3600
    )
    plan = worker._ordered(items)
    _wait_prefetch(worker)
    assert next(plan).episode_uid == "short"  # 3 items left > depth 2: plan order among the ready
    worker.close()


class _ChipEngine(_PreparingEngine):
    """A split engine that records how many device phases ran at once."""

    def __init__(self, fail_first=0) -> None:
        super().__init__()
        self.active = self.most = self.begun = 0
        self.fail_first = fail_first

    def begin(self, audio_path, *, model, embedding_model, prepared=None):
        self.active += 1
        self.begun += 1
        self.most = max(self.most, self.active)
        time.sleep(0.01)
        self.active -= 1
        if self.begun <= self.fail_first:
            raise ValueError("device")
        return prepared

    def finish(self, state):
        return EngineResult(turns=[dict(t) for t in _TURNS], sidecar=b"npz-bytes")


def _overlapped(tmp_path, monkeypatch, engine, uids):
    monkeypatch.setenv("CITYPODS_DIARIZE_OVERLAP_CLUSTER", "1")
    monkeypatch.setenv("CITYPODS_DIARIZE_ASYNC_UPLOAD", "1")
    worker, items, _fetched = _prefetch_setup(tmp_path, monkeypatch, engine, uids, depth=0)
    for item in items:
        worker._run_item(item, ew.ResourceTracker())
    worker._drain_deferred(block=True)
    return worker


def test_one_recording_is_on_the_chip_at_a_time(tmp_path, monkeypatch):
    engine = _ChipEngine()
    worker = _overlapped(tmp_path, monkeypatch, engine, ["u1", "u2", "u3", "u4", "u5"])
    assert (engine.begun, engine.most) == (5, 1)
    assert worker.timings["chip_s"] >= 0.05 and len(worker._chip_gaps) == 4
    assert len(worker._pending_transcript_records["src"]) == 5
    worker.close()


@pytest.mark.parametrize(("failures", "failed"), [(1, 0), (2, 1)])
def test_a_failed_device_phase_is_tried_twice(tmp_path, monkeypatch, failures, failed):
    worker = _overlapped(tmp_path, monkeypatch, _ChipEngine(fail_first=failures), ["u1"])
    assert worker._deferred_failed == failed
    assert bool(worker._pending_transcript_records) is not bool(failed)
    worker.close()


@pytest.mark.parametrize(("backend", "kept"), [("github-actions", ["short"]), ("gcp-tpu", None)])
def test_a_free_runner_skips_recordings_too_long_for_it(tmp_path, monkeypatch, backend, kept):
    items = [
        WorkItem(
            source_key="s", episode_uid=uid, work_class="transcript-diarize", duration_hours=hours
        )
        for uid, hours in (("short", 7.9), ("long", 8.1))
    ]
    monkeypatch.setenv("CITYPODS_DIARIZE_MAX_HOURS", "8")
    monkeypatch.setattr(tpu_records.BackgroundRecords, "_manifest", lambda self: items)
    worker = ExternalDiarizeWorker.__new__(ExternalDiarizeWorker)
    worker.config = SimpleNamespace(backend=backend)
    worker._spool = None

    assert [i.episode_uid for i in worker._manifest()] == (kept or ["short", "long"])
    assert (worker._record_spool() is None) == (backend == "gcp-tpu")
