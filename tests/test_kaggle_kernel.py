"""Kaggle kernel helpers (review/73 §4.4). The GPU path is exercised by the manual canary."""

from __future__ import annotations

import importlib.util
import io
import json
import tarfile
import urllib.error
from datetime import UTC, datetime
from pathlib import Path

import pytest

from citypods.asr import HF_PREFERRED_REVISION
from citypods.compute import kaggle as kg
from citypods.compute import kaggle_harvest as kh

PATH = Path(__file__).resolve().parents[1] / "workers" / "kaggle-asr" / "run.py"
spec = importlib.util.spec_from_file_location("kaggle_kernel_run", PATH)
run = importlib.util.module_from_spec(spec)
spec.loader.exec_module(run)


def _run_model() -> kg.KaggleRun:
    return kg.KaggleRun(
        run_id="run-abcdef",
        sha="deadbeef",
        owner="kaggle:run-abcdef",
        created_at="2026-12-19T00:00:00+00:00",
        deadline_at="2026-12-20T00:00:00+00:00",
        stop_new_items_at="2026-12-19T23:30:00+00:00",
        wall_budget_s=21600.0,
        items=[
            kg.KaggleRunItem(
                "austin", "ep-1", "https://audio.example/a.m4a", 7200.0, "r1", "v", "w"
            )
        ],
    )


def _manifest() -> dict:
    return kg.build_manifest(
        _run_model(),
        model_repo="org/model",
        model_revision=HF_PREFERRED_REVISION,
        constraints_sha256="c0ffee",
        audio_origins=["https://audio.example"],
        asr={"batch_size": 8},
    )


class _Resp:
    def __init__(self, status=201, body=b"{}"):
        self.status = status
        self._body = body

    def read(self, *_):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO(b""))


def test_the_template_has_exactly_one_placeholder_and_embeds_into_a_loadable_manifest():
    source = PATH.read_text()
    assert source.count(kg.MANIFEST_PLACEHOLDER) == 1  # embed_manifest replaces every occurrence
    script = kg.embed_manifest(
        source, _manifest(), ingest_url="https://i.example/", token="v1.1.aa"
    )
    namespace: dict = {}
    spec2 = importlib.util.spec_from_loader("embedded", loader=None)
    embedded = importlib.util.module_from_spec(spec2)
    exec(compile(script, "run.py", "exec"), embedded.__dict__)  # noqa: S102 - our own template
    loaded = embedded.load_manifest()
    assert loaded["ingest"] == {"url": "https://i.example", "token": "v1.1.aa"}
    assert loaded["items"][0]["uid"] == "ep-1" and namespace == {}


def test_audio_origin_check_is_prefix_safe():
    origins = ["https://audio.example"]
    assert run.audio_url_allowed("https://audio.example/x/a.m4a", origins)
    assert not run.audio_url_allowed("https://audio.example.evil.com/a.m4a", origins)
    assert not run.audio_url_allowed("http://audio.example/a.m4a", origins)
    assert not run.audio_url_allowed("https://other.example/a.m4a", origins)
    assert not run.audio_url_allowed("https://audio.example", origins)


def test_stop_time_is_the_earlier_of_the_relative_budget_and_the_absolute_deadline():
    manifest = {"wall_budget_s": 21600.0, "stop_new_items_at": "2026-12-19T06:00:00+00:00"}
    base = datetime(2026, 12, 19, 0, 0, tzinfo=UTC).timestamp()
    assert run.stop_time(manifest, base) == pytest.approx(base + 21600 - 1800)
    late_start = base + 4 * 3600  # a long queue wait: the absolute deadline now binds
    assert run.stop_time(manifest, late_start) == pytest.approx(
        datetime(2026, 12, 19, 6, 0, tzinfo=UTC).timestamp()
    )


def test_failure_classification_is_conservative():
    assert run.classify_failure("RuntimeError: CUDA failed with error out of memory") == "oom"
    assert (
        run.classify_failure("av.error.InvalidDataError: Invalid data found when processing")
        == "decode-error"
    )
    assert run.classify_failure("KeyError: 'weird'") == "unknown"
    assert run.item_timeout_seconds(60) == 900.0
    assert run.item_timeout_seconds(14400) == pytest.approx(14400 * 0.34)


def test_put_retries_transient_failures_then_succeeds():
    outcomes = [_http_error(503), OSError("reset"), _http_error(429), _Resp(201, b'{"ok": true}')]
    seen, sleeps = [], []

    def opener(request, timeout=0):
        seen.append(request)
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    ingest = run.Ingest("https://i.example/", "v1.1.tok", sleep=sleeps.append, opener=opener)
    assert ingest.put("run-abcdef", "ep:1", "vtt", b"WEBVTT") == "created"
    assert len(seen) == 4 and len(sleeps) == 3
    request = seen[-1]
    assert request.full_url == "https://i.example/v1/runs/run-abcdef/ep%3A1/vtt"
    assert request.get_header("Authorization") == "Bearer v1.1.tok"
    import hashlib

    assert request.get_header("X-content-sha256") == hashlib.sha256(b"WEBVTT").hexdigest()
    assert request.get_header("Content-length") == "6"


def test_put_reports_duplicates_and_does_not_retry_permanent_refusals():
    ok = run.Ingest(
        "https://i",
        "t",
        sleep=lambda s: None,
        opener=lambda r, timeout=0: _Resp(200, b'{"duplicate": true}'),
    )
    assert ok.put("run-abcdef", "u", "words", b"x") == "duplicate"

    calls = []

    def refuse(request, timeout=0):
        calls.append(1)
        raise _http_error(409)

    with pytest.raises(run.Permanent):
        run.Ingest("https://i", "t", sleep=lambda s: None, opener=refuse).put("r", "u", "vtt", b"x")
    assert len(calls) == 1
    for code in (401, 404, 413, 422):
        with pytest.raises(run.Permanent):
            run.Ingest(
                "https://i",
                "t",
                sleep=lambda s: None,
                opener=lambda r, timeout=0, c=code: (_ for _ in ()).throw(_http_error(c)),
            ).put("r", "u", "vtt", b"x")


def test_put_gives_up_after_the_retry_budget():
    def down(request, timeout=0):
        raise _http_error(503)

    sleeps = []
    ingest = run.Ingest("https://i", "t", sleep=sleeps.append, opener=down)
    with pytest.raises(RuntimeError, match="gave up"):
        ingest.put("r", "u", "vtt", b"x")
    assert len(sleeps) == len(run.RETRY_DELAYS)


def test_spool_sends_in_order_receipt_last_and_removes_files_only_when_accepted(tmp_path):
    for kind in run.KINDS:
        run.spool_write("ep1", kind, kind.encode(), tmp_path)
    order = []

    class Ok:
        def put(self, run_id, uid, kind, data):
            order.append(kind)
            return "created"

    assert run.spool_send(Ok(), "r", "ep1", tmp_path) is True
    assert order == ["words", "vtt", "receipt"]
    assert list(tmp_path.glob("ep1.*")) == []

    for kind in run.KINDS:
        run.spool_write("ep2", kind, kind.encode(), tmp_path)

    class Down:
        def put(self, *a):
            raise RuntimeError("worker down")

    assert run.spool_send(Down(), "r", "ep2", tmp_path) is False
    assert len(list(tmp_path.glob("ep2.*"))) == 3  # nothing lost


def test_spool_pack_is_one_file_with_the_names_the_harvester_reads(tmp_path):
    spool, out = tmp_path / "spool", tmp_path / "out" / "spool.tar"
    run.spool_write("ep2", "words", b"w", spool)
    run.spool_write("ep2", "vtt", b"v", spool)
    run.spool_write("ep2", "receipt", b"{}", spool)
    (spool / "ep3.vtt.part").write_bytes(b"half")
    assert run.spool_pack(spool, out) == ["ep2"]
    with tarfile.open(out) as tar:
        assert sorted(tar.getnames()) == ["ep2.receipt.json", "ep2.vtt", "ep2.words.json"]
    assert run.spool_pack(tmp_path / "empty", tmp_path / "none.tar") == []

    source = kh.SpoolSource(out)  # the harvester reads exactly these member names
    assert source.get("ep2", "words") == b"w" and source.get("ep2", "vtt") == b"v"
    source.close()


def test_receipts_pass_the_harvesters_verification():
    manifest = _manifest()
    item = manifest["items"][0]
    versions = {"faster_whisper": "1.2.1", "ctranslate2": "4.6.0"}
    receipt = run.build_receipt(
        manifest, item, versions, status="ok", gpu=1, wall_s=12.34, words=b'{"a":1}', vtt=b"WEBVTT"
    )
    run_model = _run_model()
    assert kh.verify_receipt(receipt, run_model, "ep-1", versions) is None
    failed = run.build_receipt(
        manifest, item, versions, status="failed", gpu=0, wall_s=1, reason="oom"
    )
    assert (
        kh.verify_receipt(failed, run_model, "ep-1", versions) is None and failed["reason"] == "oom"
    )
    assert json.loads(json.dumps(receipt)) == receipt
    # Provenance drift is caught by the harvester, not trusted.
    drift = run.build_receipt(
        manifest,
        item,
        {**versions, "ctranslate2": "9"},
        status="ok",
        gpu=0,
        wall_s=1,
        words=b"w",
        vtt=b"v",
    )
    assert kh.verify_receipt(drift, run_model, "ep-1", versions) == "version-mismatch:ctranslate2"


def test_partial_spool_upload_keeps_all_files_for_spool_pack(tmp_path):
    for kind in run.KINDS:
        run.spool_write("ep3", kind, kind.encode(), tmp_path)

    class FailOnVtt:
        def put(self, run_id, uid, kind, data):
            if kind == "vtt":
                raise RuntimeError("transient 503")
            return "created"

    assert run.spool_send(FailOnVtt(), "r", "ep3", tmp_path) is False
    assert sorted(p.name for p in tmp_path.glob("ep3.*")) == [
        "ep3.receipt.json",
        "ep3.vtt",
        "ep3.words.json",
    ]
    out = tmp_path / "out" / "spool.tar"
    assert run.spool_pack(tmp_path, out) == ["ep3"]


def test_handle_done_ignores_stale_timed_out_worker():
    import queue as q

    in_flight = {0: ("ep-new", 100.0, 900.0)}
    free: set[int] = set()
    ready: q.Queue = q.Queue()

    assert run._handle_done(in_flight, free, ready, 0, "ep-old") is False
    assert in_flight == {0: ("ep-new", 100.0, 900.0)}
    assert free == set()
    assert ready.empty()

    assert run._handle_done(in_flight, free, ready, 0, "ep-new") is True
    assert in_flight == {}
    assert free == {0}
    assert ready.get_nowait() == "ep-new"


def test_run_kaggle_dispatch_rejects_nonpositive_max_items():
    from citypods.compute.kaggle_dispatch import run_kaggle_dispatch

    with pytest.raises(ValueError, match="max_items"):
        run_kaggle_dispatch(max_items=0)


def test_cudnn_load_error_is_classified_as_unknown_not_oom():
    assert run.classify_failure("Could not load library libcudnn_ops_infer.so.8") == "unknown"


def test_sender_loop_skips_retries_during_ingest_outage(tmp_path):
    import queue as q

    for uid in ("ep1", "ep2", "ep3"):
        for kind in run.KINDS:
            run.spool_write(uid, kind, b"x", tmp_path)

    puts = []

    class OutageIngest:
        def health(self):
            return False

        def put(self, run_id, uid, kind, data):
            puts.append(uid)
            raise RuntimeError("503")

    ready: q.Queue = q.Queue()
    for uid in ("ep1", "ep2", "ep3", None):
        ready.put(uid)
    unsent: set[str] = set()
    # Patch SPOOL_DIR via monkeypatch-free local wrapper? spool_send defaults SPOOL_DIR, so call
    # sender_loop with run.SPOOL_DIR temporarily pointed at tmp_path.
    orig = run.SPOOL_DIR
    run.SPOOL_DIR = tmp_path
    try:
        run.sender_loop(OutageIngest(), "r", ready, unsent)
    finally:
        run.SPOOL_DIR = orig

    assert puts == ["ep1"]  # ep2 and ep3 skipped retries while health() was False
    assert unsent == {"ep1", "ep2", "ep3"}


def test_ingest_client_sets_custom_user_agent():
    seen = []

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def fake_open(req, timeout=20):
        seen.append(req.get_header("User-agent"))
        return Resp()

    ingest = run.Ingest("https://example.workers.dev", "tok", opener=fake_open)
    assert ingest.health() is True
    assert ingest.put("run-1", "ep-1", "vtt", b"WEBVTT") == "created"
    assert seen == ["citypods-kaggle-asr/1.0", "citypods-kaggle-asr/1.0"]


def test_nvidia_lib_dirs_finds_dist_packages(tmp_path, monkeypatch):
    import site
    import sys

    cublas = tmp_path / "dist-packages" / "nvidia" / "cublas" / "lib"
    cudnn = tmp_path / "dist-packages" / "nvidia" / "cudnn" / "lib"
    cublas.mkdir(parents=True)
    cudnn.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "empty-prefix"))
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(tmp_path / "dist-packages")])
    assert run.nvidia_lib_dirs() == sorted([str(cublas), str(cudnn)])


# ── CPU prefetch pipeline ────────────────────────────────────────────────────────────────────


def _write_wav(path: Path, seconds: float, rate: int = 8000, channels: int = 1) -> None:
    import wave

    import numpy as np

    rng = np.random.default_rng(7)
    pcm = (rng.standard_normal(int(seconds * rate) * channels) * 3000).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())


def _clean_python(code: str, *args: str) -> str:
    """Run *code* in a fresh interpreter: tests/test_asr.py leaves a stub ``faster_whisper`` in
    ``sys.modules``, which would hide the real decoder from these checks."""
    import subprocess
    import sys

    prelude = (
        "import importlib.util, sys\n"
        "if not all(importlib.util.find_spec(m) for m in ('av', 'faster_whisper', 'numpy')):\n"
        "    sys.exit(77)\n"
        f"spec = importlib.util.spec_from_file_location('kernel_run', {str(PATH)!r})\n"
        "run = importlib.util.module_from_spec(spec); spec.loader.exec_module(run)\n"
    )
    done = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, "-c", prelude + code, *args], capture_output=True, text=True, check=False
    )
    if done.returncode == 77:
        pytest.skip("av / faster-whisper / numpy not installed")
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.mark.parametrize("spill_to_disk", [False, True])
def test_streamed_decode_is_bit_identical_to_faster_whisper_decode_audio(tmp_path, spill_to_disk):
    """The kernel decodes into a file chunk by chunk; the samples must equal what transcribe()
    would have decoded itself, or the production recipe silently changes."""
    wav = tmp_path / "a.wav"
    _write_wav(wav, seconds=75, rate=44100, channels=2)  # > 2 groups of 500000 samples
    out = _clean_python(
        """
import sys, tempfile
from pathlib import Path
import numpy as np
from faster_whisper.audio import decode_audio

wav, dest, spill = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] == "1"
expected = decode_audio(str(wav))
with tempfile.SpooledTemporaryFile(max_size=1 if spill else 1 << 30) as blob:
    blob.write(wav.read_bytes())
    blob.seek(0)
    samples = run.decode_to_file(blob, dest)
got = np.fromfile(dest, dtype=np.float32)
print(samples == expected.size, got.dtype == expected.dtype, np.array_equal(got, expected))
""",
        str(wav),
        str(tmp_path / "out" / "a.f32"),
        "1" if spill_to_disk else "0",
    )
    assert out.split() == ["True", "True", "True"]


def test_decode_failure_leaves_no_file_and_classifies_as_decode_error(tmp_path):
    dest = tmp_path / "x.f32"
    out = _clean_python(
        """
import io, sys
from pathlib import Path

dest = Path(sys.argv[1])
try:
    run.decode_to_file(io.BytesIO(b"this is not audio" * 100), dest)
except Exception as exc:
    print(run.classify_failure(f"{type(exc).__name__}: {exc}"), dest.exists())
""",
        str(dest),
    )
    assert out.split() == ["decode-error", "False"]


def test_memory_budget_blocks_until_released_and_admits_an_oversize_item_alone():
    import threading

    budget = run.MemoryBudget(100)
    cancel = threading.Event()
    assert budget.acquire(60, cancel)
    admitted = []
    t = threading.Thread(target=lambda: admitted.append(budget.acquire(60, cancel)))
    t.start()
    t.join(timeout=0.3)
    assert t.is_alive(), "60 + 60 > 100 must wait"
    budget.release(60)
    t.join(timeout=3)
    assert admitted == [True]
    budget.release(60)
    assert budget.acquire(500, cancel), "an item bigger than the budget runs when nothing else does"
    assert budget.peak == 500


def test_memory_budget_acquire_gives_up_when_cancelled():
    import threading

    budget = run.MemoryBudget(10)
    cancel = threading.Event()
    assert budget.acquire(10, cancel)
    threading.Timer(0.2, cancel.set).start()
    assert budget.acquire(5, cancel) is False


def _prefetcher(items, fetch, decode, tmp_path, **kw):
    import queue as q

    inbox: q.Queue = q.Queue()
    budget = run.MemoryBudget(kw.pop("limit", 10**9))
    pf = run.Prefetcher(
        items,
        fetch=fetch,
        decode=decode,
        dest_dir=tmp_path,
        budget=budget,
        inbox=inbox,
        download_threads=kw.pop("download_threads", 4),
        decode_threads=kw.pop("decode_threads", 3),
    )
    return pf, inbox, budget


class _Blob:
    def close(self):
        pass


def _fake_decode(source, dest, on_chunk=None):
    dest.write_bytes(b"\0" * 16)
    return 16_000  # one second


def _drain(inbox, n, timeout=10):
    import queue as q

    out = []
    for _ in range(n):
        try:
            out.append(inbox.get(timeout=timeout))
        except q.Empty:
            break
    return out


def test_prefetch_delivers_whichever_item_is_ready_first_not_claim_order(tmp_path):
    """A long recording claimed first must not hold up the short ones behind it."""
    import time

    items = [{"uid": "long", "duration_s": 1}, {"uid": "s1", "duration_s": 1}, {"uid": "s2"}]

    def fetch(item):
        time.sleep(0.6 if item["uid"] == "long" else 0.0)
        return _Blob()

    pf, inbox, _ = _prefetcher(items, fetch, _fake_decode, tmp_path)
    pf.start()
    order = [m[1].item["uid"] for m in _drain(inbox, 3)]
    pf.cancel()
    assert sorted(order) == ["long", "s1", "s2"]
    assert order[-1] == "long"


def test_prefetch_keeps_decoded_bytes_within_the_budget(tmp_path):
    import time

    items = [{"uid": f"e{i}", "duration_s": 10} for i in range(12)]  # 640 KB each estimated

    def decode(source, dest, on_chunk=None):
        dest.write_bytes(b"\0")
        return 160_000  # == the estimate

    pf, inbox, budget = _prefetcher(items, lambda _i: _Blob(), decode, tmp_path, limit=2_000_000)
    pf.start()
    seen = 0
    for _ in range(12):
        msg = inbox.get(timeout=10)
        assert msg[0] == "prepared"
        time.sleep(0.02)  # a GPU working on it
        budget.release(msg[1].reserved)
        seen += 1
    pf.cancel()
    assert seen == 12
    assert 0 < budget.peak <= 2_000_000


def test_prefetch_routes_download_and_decode_failures_without_stopping_the_rest(tmp_path):
    items = [{"uid": "bad-dl", "duration_s": 1}, {"uid": "bad-dec", "duration_s": 1}]
    items.append({"uid": "good", "duration_s": 1})

    def fetch(item):
        if item["uid"] == "bad-dl":
            raise RuntimeError("HTTPError: HTTP Error 403: Forbidden")
        return _Blob()

    def decode(source, dest, on_chunk=None):
        if dest.name.startswith("bad-dec"):
            raise RuntimeError("Invalid data found when processing input")
        return _fake_decode(source, dest)

    pf, inbox, budget = _prefetcher(items, fetch, decode, tmp_path)
    pf.start()
    msgs = _drain(inbox, 3)
    pf.cancel()
    by_kind = {(m[0], (m[1].item if m[0] == "prepared" else m[1])["uid"]) for m in msgs}
    assert by_kind == {("prep-failed", "bad-dl"), ("prep-failed", "bad-dec"), ("prepared", "good")}
    failed = {m[1]["uid"]: m[3] for m in msgs if m[0] == "prep-failed"}
    assert failed == {"bad-dl": "download", "bad-dec": "decode"}
    assert budget.used == 16_000 * 4, "a failed decode returns its reservation"


def test_prefetch_cancel_stops_every_thread_even_when_blocked_on_the_budget(tmp_path):
    import time

    items = [{"uid": f"e{i}", "duration_s": 1} for i in range(40)]
    pf, inbox, budget = _prefetcher(
        items, lambda _i: _Blob(), _fake_decode, tmp_path, limit=64_000 * 2, decode_threads=2
    )
    pf.start()
    time.sleep(0.3)  # two decoded items hold the whole budget; the rest are blocked on it
    pf.cancel()
    pf.join(timeout=5)
    assert all(not t.is_alive() for t in pf._threads)
    assert inbox.qsize() <= 3


def test_pick_decoded_dir_prefers_tmpfs_and_clamps_the_budget_to_its_free_space(
    tmp_path, monkeypatch
):
    import collections

    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _p: usage(10**10, 0, 2 * 1024**3))
    path, kind, limit = run.pick_decoded_dir(8 * 1024**3, shm_dir=tmp_path / "shm")
    assert (path, kind) == (tmp_path / "shm", "shm")
    assert limit == int(2 * 1024**3 * 0.9)

    monkeypatch.setattr(run.shutil, "disk_usage", lambda _p: usage(64 << 20, 0, 60 << 20))
    path, kind, limit = run.pick_decoded_dir(8 * 1024**3, disk_dir=tmp_path / "disk")
    assert (path, kind, limit) == (tmp_path / "disk", "disk", 8 * 1024**3)


def test_idle_clock_separates_starved_time_from_tail_time():
    clock = run.IdleClock(2, now=100.0)
    clock.tick(110.0, free={0}, undispatched=3)  # gpu0 idle 10 s while work remained
    clock.tick(115.0, free={0, 1}, undispatched=0)  # both idle 5 s with nothing left
    assert clock.starved == [10.0, 0.0]
    assert clock.tail == [5.0, 5.0]


def test_profile_reports_occupancy_and_generate_share_and_stays_under_the_receipt_cap():
    clock = run.IdleClock(1, 0.0)
    clock.starved[0] = 25.0
    budget = run.MemoryBudget(8 * run.GIB)
    budget.peak = 3 * run.GIB
    rows = [{"uid": f"e{i}", "setup_s": 1.0, "generate_s": 9.0} for i in range(3)]
    profile = run.build_profile(
        gpu_stats=[{"load_s": 5.0, "items": 3, "occupied_s": 75.0, "generate_s": 60.0}],
        clock=clock,
        item_stats=rows,
        budget=budget,
        store="shm",
        cfg=run.DEFAULT_PREFETCH,
        max_ready=2,
        wall_s=120.0,
    )
    gpu = profile["gpus"][0]
    assert gpu["occupancy"] == 0.75
    assert gpu["generate_share"] == 0.6
    assert profile["stages_s"]["generate"] == 27.0
    assert profile["peak_decoded_gib"] == 3.0
    assert run.summary_profile(profile)["items"] == rows

    many = {**profile, "items": [{"uid": f"e{i:04d}", "pad": "x" * 100} for i in range(2000)]}
    slim = run.summary_profile(many)
    assert "items" not in slim and slim["gpus"] == profile["gpus"]


def test_order_items_is_longest_first_unless_the_manifest_says_as_given():
    items = [{"uid": "a", "duration_s": 10}, {"uid": "b", "duration_s": 30}, {"uid": "c"}]
    assert [i["uid"] for i in run.order_items({"items": items})] == ["b", "a", "c"]
    shuffled = {"items": items, "asr": {"order": "as-given"}}
    assert [i["uid"] for i in run.order_items(shuffled)] == ["a", "b", "c"]


def test_prefetch_settings_merge_manifest_overrides_onto_defaults():
    cfg = run.prefetch_settings({"asr": {"prefetch": {"decode_threads": 5}}})
    assert cfg["decode_threads"] == 5
    assert cfg["download_threads"] == run.DEFAULT_PREFETCH["download_threads"]


def _fake_gpu_worker(gpu, manifest, work, events, generation=1):
    """Stands in for the CUDA worker: 'transcribes' for duration_s * 0.05 s and spools a result."""
    import time

    import numpy as np

    time.sleep(0.1)
    events.put(("ready", gpu, "", time.time(), {"model_load_s": 0.1, "gen": generation}))
    while True:
        item = work.get()
        if item is None:
            return
        began = time.monotonic()
        if item.get("precomputed"):
            # features were prepared by the CPU threads and the waveform is gone
            assert item["precomputed"]["marker"] == item["uid"]
            assert item["decoded_path"].endswith(".feat")
            assert item["decoded_path"].replace(".feat", ".f32") not in [
                str(p) for p in Path(item["decoded_path"]).parent.iterdir()
            ]
        assert (
            np.memmap(item["decoded_path"], dtype=np.float32, mode="c").size == 4
        )  # mapped, not copied
        time.sleep(float(item["duration_s"]) * 0.05)
        uid = item["uid"]
        run.spool_write(uid, "words", b"{}")
        run.spool_write(uid, "vtt", b"WEBVTT")
        run.spool_write(uid, "receipt", b"{}")
        took = time.monotonic() - began
        events.put(
            (
                "done",
                gpu,
                uid,
                time.time(),
                {
                    "worker_s": took,
                    "generate_s": took,
                    "setup_s": 0.0,
                    "status": "ok",
                    "gen": generation,
                },
            )
        )


def _scheduler_harness(
    monkeypatch,
    tmp_path,
    durations,
    *,
    fetch_delay=None,
    limit_gib=8.0,
    decode_delay=0.0,
    precompute=False,
    real_samples=0,
):
    import multiprocessing
    import time

    now = datetime.now(UTC)
    manifest = {
        "run_id": "run-abcdef",
        "sha": "deadbeef",
        "deadline_at": (now.replace(year=now.year + 1)).isoformat(),
        "stop_new_items_at": (now.replace(year=now.year + 1)).isoformat(),
        "wall_budget_s": 3600,
        "model": {"repo": "org/model", "revision": "rev"},
        "audio_origins": ["https://audio.example"],
        "asr": {
            "batch_size": 8,
            "order": "as-given",
            "prefetch": {
                "max_decoded_gib": limit_gib,
                "download_threads": 3,
                "decode_threads": 2,
                "precompute": precompute,
            },
        },
        "ingest": {"url": "https://ingest.example", "token": "t"},
        "items": [
            {"uid": uid, "audio_url": f"https://audio.example/{uid}", "duration_s": dur}
            for uid, dur in durations.items()
        ],
    }
    sent: list[tuple[str, str]] = []

    class FakeIngest:
        def __init__(self, *_a, **_k): ...
        def health(self):
            return True

        def put(self, run_id, uid, kind, data):
            sent.append((uid, kind))
            return "created"

    def fake_download(url, out, _origins):
        uid = url.rsplit("/", 1)[1]
        time.sleep((fetch_delay or {}).get(uid, 0.0))
        if uid == "broken":
            raise RuntimeError("HTTPError: HTTP Error 403: Forbidden")
        out.write(b"x" * 1000)

    def fake_decode(_source, dest, on_chunk=None):
        dest.parent.mkdir(parents=True, exist_ok=True)
        time.sleep(decode_delay)  # holds its reservation, so a second decode must wait
        dest.write_bytes(np_zeros4())
        return real_samples or 4

    def np_zeros4():
        return b"\0" * 16

    fork = multiprocessing.get_context("fork")
    monkeypatch.setattr(run.mp, "get_context", lambda _m: fork)
    monkeypatch.setattr(run, "load_manifest", lambda: manifest)
    monkeypatch.setattr(run, "Ingest", FakeIngest)
    monkeypatch.setattr(run, "assert_two_gpus", lambda: 2)
    monkeypatch.setattr(run, "bootstrap", lambda _m: None)
    monkeypatch.setattr(run, "gpu_worker", _fake_gpu_worker)
    monkeypatch.setattr(run, "download_audio", fake_download)
    monkeypatch.setattr(run, "decode_to_file", fake_decode)

    def fake_precompute(audio_path, _feature_kwargs):
        out = audio_path.with_suffix(".feat")
        out.write_bytes(b"\0" * 16)
        audio_path.unlink(missing_ok=True)
        return out, 16, {"marker": audio_path.stem}

    monkeypatch.setattr(run, "grow_shm", lambda _want: {"outcome": "test"})
    monkeypatch.setattr(run, "precompute_features", fake_precompute)
    import citypods.asr

    monkeypatch.setattr(citypods.asr, "feature_kwargs_from_model_dir", lambda _d: {})
    monkeypatch.setattr(run, "SPOOL_DIR", tmp_path / "spool")
    monkeypatch.setattr(run, "AUDIO_DIR", tmp_path / "overflow")
    monkeypatch.setattr(run, "OUTPUT_TAR", tmp_path / "out" / "spool.tar")
    monkeypatch.setattr(run, "installed_versions_safe", lambda: {})
    monkeypatch.setattr(
        run,
        "pick_decoded_dir",
        lambda budget, **_k: (tmp_path / "decoded", "shm", budget),
    )
    return manifest, sent


@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_main_keeps_both_gpus_fed_and_runs_ready_items_out_of_order(monkeypatch, tmp_path, capsys):
    """End to end with fake download/decode/GPU: a slow download claimed first must not stall the
    GPUs, a failed download is receipted without a GPU, and the profile reports it all."""
    durations = {"slow": 20, "a": 8, "b": 8, "broken": 4, "c": 8, "d": 8}
    _manifest, sent = _scheduler_harness(
        monkeypatch, tmp_path, durations, fetch_delay={"slow": 1.5}
    )
    assert run.main() == 0

    out = capsys.readouterr().out
    profile = json.loads(
        next(ln for ln in out.splitlines() if ln.startswith("KAGGLE_PROFILE "))[15:]
    )
    ran = [row["uid"] for row in profile["items"]]
    assert set(ran) == {"slow", "a", "b", "c", "d"}  # "broken" never reached a GPU
    assert ran[-1] == "slow" or ran.index("slow") > ran.index("a"), "slow download did not block"
    assert {uid for uid, kind in sent if kind == "receipt"} == set(durations) | {"_run"}
    assert profile["decoded_store"] == "shm"
    assert profile["peak_decoded_gib"] < 0.001
    # Which GPU takes which item depends on process start-up timing; every item must run once.
    assert sum(g["items"] for g in profile["gpus"]) == 5
    assert not list((tmp_path / "decoded").glob("*.f32")), "decoded audio is cleaned up"
    summary = json.loads(out.strip().splitlines()[-1])
    assert summary["items_done"] == 6 and summary["unsent"] == []


@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_main_never_exceeds_the_decoded_audio_budget(monkeypatch, tmp_path, capsys):
    # Each fake item reserves its estimate (duration_s * 64 KB) until the real size replaces it;
    # a ~1 MB budget forces the decode threads to wait for the GPUs to free memory.
    durations = {f"e{i}": 10 for i in range(8)}  # 640 KB estimated each
    monkeypatch.setattr(run, "DEFAULT_PREFETCH", {**run.DEFAULT_PREFETCH})
    _scheduler_harness(
        monkeypatch, tmp_path, durations, limit_gib=1_000_000 / run.GIB, decode_delay=0.2
    )
    assert run.main() == 0
    out = capsys.readouterr().out
    profile = json.loads(
        next(ln for ln in out.splitlines() if ln.startswith("KAGGLE_PROFILE "))[15:]
    )
    assert len(profile["items"]) == 8
    # Real size is 16 bytes, so the estimate is what bounded concurrency: one item at a time.
    assert profile["budget_wait_s"] > 0


def test_memory_budget_grow_is_refused_while_others_hold_memory_but_allowed_alone():
    budget = run.MemoryBudget(100)
    import threading

    cancel = threading.Event()
    assert budget.acquire(40, cancel) and budget.acquire(40, cancel)
    assert budget.grow(40, 60) is True  # 60 + 40 == 100
    assert budget.grow(60, 61) is False  # would pass the limit with the other holder present
    budget.release(40)
    assert budget.grow(60, 500) is True, "the only holder may exceed the limit"
    assert budget.peak == 500


def test_prefetch_spills_to_disk_when_a_decode_outgrows_its_estimate(tmp_path):
    """Duration said 1 s (64 KB) but the file is much longer: while another item holds memory the
    growth is refused and the item is re-decoded to the overflow directory, not failed."""
    store, overflow = tmp_path / "shm", tmp_path / "disk"
    store.mkdir()
    calls: list[tuple[str, bool]] = []

    def decode(source, dest, on_chunk=None):
        calls.append((dest.parent.name, on_chunk is not None))
        if on_chunk is not None and not on_chunk(10_000_000):  # 10 MB, far past the estimate
            raise run.BudgetExceeded("too big")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0")
        return 100

    class Blob(_Blob):
        def seek(self, _n):
            pass

    import queue as q
    import threading

    inbox: q.Queue = q.Queue()
    budget = run.MemoryBudget(1_000_000)
    assert budget.acquire(500_000, threading.Event())  # another item holds half the budget
    pf = run.Prefetcher(
        [{"uid": "big", "duration_s": 1}],
        fetch=lambda _i: Blob(),
        decode=decode,
        dest_dir=store,
        budget=budget,
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        overflow_dir=overflow,
    )
    pf.start()
    msg = inbox.get(timeout=5)
    pf.cancel()
    assert msg[0] == "prepared" and msg[1].path == overflow / "big.f32"
    assert calls == [("shm", True), ("disk", False)]


def test_prefetch_spills_when_tmpfs_is_full(tmp_path):
    import errno

    store, overflow = tmp_path / "shm", tmp_path / "disk"

    def decode(source, dest, on_chunk=None):
        if dest.parent == store:
            raise OSError(errno.ENOSPC, "No space left on device")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0")
        return 100

    class Blob(_Blob):
        def seek(self, _n):
            pass

    import queue as q

    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "x", "duration_s": 1}],
        fetch=lambda _i: Blob(),
        decode=decode,
        dest_dir=store,
        budget=run.MemoryBudget(10**9),
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        overflow_dir=overflow,
    )
    pf.start()
    msg = inbox.get(timeout=5)
    pf.cancel()
    assert msg[0] == "prepared" and msg[1].path == overflow / "x.f32"


def test_prefetch_join_closes_downloads_that_were_never_decoded(tmp_path):
    import queue as q
    import threading

    closed: list[str] = []

    class Blob:
        def __init__(self, uid):
            self.uid = uid

        def close(self):
            closed.append(self.uid)

    budget = run.MemoryBudget(10)  # nothing fits: every decoder blocks holding a download
    assert budget.acquire(10, threading.Event())
    pf = run.Prefetcher(
        [{"uid": f"e{i}", "duration_s": 100} for i in range(6)],
        fetch=lambda item: Blob(item["uid"]),
        decode=_fake_decode,
        dest_dir=tmp_path,
        budget=budget,
        inbox=q.Queue(),
        download_threads=3,
        decode_threads=2,
    )
    pf.start()
    import time

    time.sleep(0.4)
    pf.cancel()
    pf.join(timeout=5)
    assert sorted(closed) == sorted(f"e{i}" for i in range(6))
    assert pf._downloaded.empty()


def test_decode_to_file_stops_when_the_size_callback_refuses(tmp_path):
    wav = tmp_path / "a.wav"
    _write_wav(wav, seconds=75, rate=16000)
    out = _clean_python(
        """
import sys
from pathlib import Path

wav, dest = Path(sys.argv[1]), Path(sys.argv[2])
try:
    with open(wav, "rb") as blob:
        run.decode_to_file(blob, dest, on_chunk=lambda nbytes: nbytes < 1_000_000)
except run.BudgetExceeded:
    print("exceeded", dest.exists())
""",
        str(wav),
        str(tmp_path / "x.f32"),
    )
    assert out.split() == ["exceeded", "False"]


@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_main_with_precompute_hands_the_gpu_features_and_reports_prepare_time(
    monkeypatch, tmp_path, capsys
):
    durations = {"a": 4, "b": 4, "c": 4, "d": 4}
    _scheduler_harness(monkeypatch, tmp_path, durations, precompute=True, decode_delay=0.05)
    assert run.main() == 0

    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("KAGGLE_PROFILE "))
    profile = json.loads(line[15:])
    assert profile["precompute"] is True
    assert "resources" in profile and "gpus" in profile["resources"]
    assert len(profile["items"]) == 4 and all("prepare_s" in row for row in profile["items"])
    assert "prepare" in profile["stages_s"]
    assert [p.name for p in (tmp_path / "decoded").glob("*")] == []


def test_prefetch_with_prepare_reserves_extra_while_preparing_then_keeps_only_the_features(
    tmp_path,
):
    import queue as q

    seen: dict[str, int] = {}
    budget = run.MemoryBudget(10**9)

    def prepare(audio_path):
        seen["during"] = budget.used  # the reservation while the waveform exists
        out = audio_path.with_suffix(".feat")
        out.write_bytes(b"\0" * 100)
        audio_path.unlink(missing_ok=True)
        return out, 100, {"n_rows": 1}

    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "e", "duration_s": 10}],
        fetch=lambda _i: _Blob(),
        decode=_fake_decode,
        dest_dir=tmp_path,
        budget=budget,
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        prepare=prepare,
    )
    pf.start()
    msg = inbox.get(timeout=5)
    pf.cancel()
    assert msg[0] == "prepared"
    prepared = msg[1]
    assert seen["during"] == int(10 * run.SAMPLE_RATE * run.FLOAT32_BYTES * run.PREPARE_FACTOR)
    assert prepared.path.suffix == ".feat" and prepared.meta == {"n_rows": 1}
    assert prepared.reserved == 100 and budget.used == 100


def test_prefetch_routes_a_prepare_failure_and_frees_its_memory(tmp_path):
    import queue as q

    def prepare(audio_path):
        raise RuntimeError("onnxruntime exploded")

    budget = run.MemoryBudget(10**9)
    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "e", "duration_s": 1}],
        fetch=lambda _i: _Blob(),
        decode=_fake_decode,
        dest_dir=tmp_path,
        budget=budget,
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        prepare=prepare,
    )
    pf.start()
    msg = inbox.get(timeout=5)
    pf.cancel()
    assert msg[0] == "prep-failed" and msg[3] == "prepare"
    assert budget.used == 0 and not list(tmp_path.glob("*.f32"))


def test_nvidia_smi_and_proc_stat_rows_parse_and_junk_is_ignored():
    assert run.parse_smi_line("1, 87, 10234\n") == (1, 87.0, 10234.0)
    assert run.parse_smi_line("1, [N/A], 10") is None
    assert run.parse_smi_line("GPU is lost") is None

    first = "cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 1 1 1 1 0 0 0 0 0\n"
    assert run.parse_proc_stat(first) == (150.0, 1000.0)  # iowait counts as idle
    assert run.parse_proc_stat("intr 5") is None


def test_resource_summary_reports_utilization_overall_and_while_a_worker_held_an_item():
    sampler = run.ResourceSampler()
    sampler.gpu = [
        (1.0, 0, 90.0, 5000.0),
        (2.0, 0, 70.0, 9000.0),
        (3.0, 0, 10.0, 100.0),  # idle: outside the busy span
        (1.0, 1, 50.0, 4000.0),
    ]
    sampler.cpu = [(1.0, 0.5), (2.0, 0.7), (3.0, 0.1)]
    out = sampler.summary({0: [(0.5, 2.5)], 1: []}, cpus=4)
    gpu0 = out["gpus"][0]
    assert gpu0["util_pct"] == 56.7 and gpu0["util_pct_while_busy"] == 80.0
    assert gpu0["mem_peak_mib"] == 9000.0 and gpu0["samples"] == 3
    assert out["gpus"][1]["util_pct_while_busy"] is None
    assert out["cpu_busy_pct"] == 43.3 and out["cpu_busy_pct_while_gpu_busy"] == 60.0
    assert out["vcpus"] == 4


def test_resource_sampler_degrades_quietly_without_nvidia_smi():
    import time

    sampler = run.ResourceSampler(period_s=0.05, smi_cmd=["definitely-not-a-real-binary"])
    sampler.start()
    time.sleep(0.2)
    sampler.stop()
    assert sampler.gpu == [] and sampler.summary({})["gpus"] == []


def test_timed_ct2_totals_the_heavy_calls_and_passes_everything_through():
    import time

    class Fake:
        is_multilingual = True

        def generate(self, x):
            time.sleep(0.02)
            return x * 2

        def align(self, x):
            time.sleep(0.01)
            return x

        def other(self):
            return "untimed"

    totals: dict[str, float] = {}
    proxy = run.TimedCt2(Fake(), totals)
    assert proxy.generate(3) == 6 and proxy.align(1) == 1 and proxy.other() == "untimed"
    assert proxy.is_multilingual is True
    assert totals["generate"] >= 0.02 and totals["align"] >= 0.01 and "other" not in totals


def test_prefetch_failures_are_queued_as_text_not_as_exceptions_with_tracebacks(tmp_path):
    import queue as q

    def fetch(_item):
        raise RuntimeError("HTTPError: HTTP Error 403: Forbidden")

    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "e", "duration_s": 1}],
        fetch=fetch,
        decode=_fake_decode,
        dest_dir=tmp_path,
        budget=run.MemoryBudget(10**9),
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
    )
    pf.start()
    msg = inbox.get(timeout=5)
    pf.cancel()
    assert msg[0] == "prep-failed" and msg[3] == "download"
    assert msg[2] == "RuntimeError: HTTPError: HTTP Error 403: Forbidden"
    assert run.classify_failure(msg[2]) == "unknown"


def test_a_spilled_recording_is_readmitted_at_its_full_preparation_footprint(tmp_path):
    """After a spill the reservation still reflects the failed attempt; preparing needs the
    waveform, the collected speech and the features, so the budget must cover that first."""
    import queue as q
    import threading

    store, overflow = tmp_path / "shm", tmp_path / "disk"
    store.mkdir()
    seen: dict[str, int] = {}

    def decode(source, dest, on_chunk=None):
        if on_chunk is not None and not on_chunk(10_000_000):
            raise run.BudgetExceeded("too big")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\0")
        return 250_000  # 1 MB of float32 once decoded

    def prepare(audio_path):
        seen["during"] = budget.used
        out = audio_path.with_suffix(".feat")
        out.write_bytes(b"\0" * 10)
        audio_path.unlink(missing_ok=True)
        return out, 10, {"n_rows": 1}

    class Blob(_Blob):
        def seek(self, _n):
            pass

    budget = run.MemoryBudget(10_000_000)
    assert budget.acquire(5_000_000, threading.Event())  # another item holds half the budget
    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "big", "duration_s": 1}],
        fetch=lambda _i: Blob(),
        decode=decode,
        dest_dir=store,
        budget=budget,
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        overflow_dir=overflow,
        prepare=prepare,
    )
    pf.start()
    msg = inbox.get(timeout=5)
    pf.cancel()
    assert msg[0] == "prepared"
    expected = int(250_000 * run.FLOAT32_BYTES * run.PREPARE_FACTOR)
    assert seen["during"] == 5_000_000 + expected
    assert budget.used == 5_000_000 + 10


def test_grow_shm_reports_what_happened_and_never_raises(monkeypatch, tmp_path):
    import collections

    usage = collections.namedtuple("usage", "total used free")
    sizes = iter([usage(1 << 26, 0, 1 << 26), usage(1 << 26, 0, 1 << 26)])
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _p: next(sizes))

    class Done:
        returncode = 1
        stderr = "mount: permission denied"

    calls = []
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: calls.append(a[0]) or Done())
    info = run.grow_shm(4 << 30, tmp_path)
    assert info["outcome"].startswith("refused: mount: permission denied")
    assert calls[0][:2] == ["mount", "-o"] and calls[0][2].startswith("remount,size=")

    big = iter([usage(8 << 30, 0, 8 << 30)])
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _p: next(big))
    assert run.grow_shm(1 << 30, tmp_path)["outcome"] == "already large enough"

    def missing(_p):
        raise OSError("no /dev/shm")

    monkeypatch.setattr(run.shutil, "disk_usage", missing)
    assert run.grow_shm(1 << 30, tmp_path)["outcome"].startswith("unavailable")


def test_the_decoded_audio_budget_is_capped_by_available_ram(monkeypatch, tmp_path):
    import collections

    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _p: usage(64 << 30, 0, 64 << 30))
    _path, kind, limit = run.pick_decoded_dir(
        16 * run.GIB, shm_dir=tmp_path / "s", mem_available=10 * run.GIB
    )
    assert kind == "shm" and limit == 5 * run.GIB  # tmpfs is RAM: half of what is available
    _path, _kind, limit = run.pick_decoded_dir(
        16 * run.GIB, shm_dir=tmp_path / "s", mem_available=64 * run.GIB
    )
    assert limit == 16 * run.GIB


def test_probe_duration_reads_the_container_without_decoding(tmp_path):
    wav = tmp_path / "a.wav"
    _write_wav(wav, seconds=75, rate=16000)
    out = _clean_python(
        """
import sys
from pathlib import Path

with open(sys.argv[1], "rb") as blob:
    seconds = run.probe_duration_s(blob)
    print(round(seconds), run.probe_duration_s(__import__("io").BytesIO(b"not audio" * 50)))
""",
        str(wav),
    )
    assert out.split() == ["75", "None"]


def test_a_missing_duration_is_probed_so_the_reservation_matches_the_recording(tmp_path):
    import queue as q

    seen: dict[str, int] = {}
    budget = run.MemoryBudget(10**10)

    def decode(source, dest, on_chunk=None):
        seen["during"] = budget.used
        dest.write_bytes(b"\0")
        return 16_000 * 600  # ten minutes

    class Blob(_Blob):
        def seek(self, _n):
            pass

    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "e", "duration_s": 0}],
        fetch=lambda _i: Blob(),
        decode=decode,
        dest_dir=tmp_path,
        budget=budget,
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        probe=lambda _blob: 600.0,
    )
    pf.start()
    assert inbox.get(timeout=5)[0] == "prepared"
    pf.cancel()
    assert seen["during"] == int(600 * 1.02 * run.SAMPLE_RATE * run.FLOAT32_BYTES)
    assert seen["during"] != run.GIB // 4, "not the 256 MiB guess"


def test_proc_stat_diskstats_and_iowait_parse():
    stat = "cpu  100 0 50 800 50 0 0 0 0 0\n"
    assert run.parse_cpu_times(stat) == (150.0, 1000.0, 50.0)
    disks = (
        "   8       0 sda 100 0 2048 5 40 0 4096 9 0 0 0\n"
        "   8       1 sda1 99 0 2000 5 39 0 4000 9 0 0 0\n"
        " 259       0 nvme0n1 10 0 100 1 5 0 50 1 0 0 0\n"
        "   7       0 loop0 1 0 8 0 0 0 0 0 0 0 0\n"
    )
    assert run.parse_diskstats(disks) == (2048 + 100, 4096 + 50)  # partitions and loops skipped
    assert run.parse_diskstats("   7       0 loop0 1 0 8 0 0 0 0 0 0 0 0\n") is None


def test_resource_summary_reports_disk_traffic_and_iowait():
    sampler = run.ResourceSampler()
    sampler.disk = [(0.0, 0, 0), (1.0, 0, 2048), (2.0, 1024, 2048 + 20480)]
    sampler.iowait = [0.02, 0.06]
    out = sampler.summary({})
    assert out["cpu_iowait_pct"] == 4.0
    assert out["disk"] == {"read_mib": 0.5, "written_mib": 11.0, "write_peak_mib_s": 10.0}
    assert run.ResourceSampler().summary({})["disk"] == {}


@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_main_uses_the_decoded_length_when_the_manifest_has_no_duration(
    monkeypatch, tmp_path, capsys
):
    durations = {"a": 0, "b": 0, "c": 0}
    _scheduler_harness(monkeypatch, tmp_path, durations, real_samples=16_000 * 90)
    assert run.main() == 0

    out = capsys.readouterr().out
    line = next(ln for ln in out.splitlines() if ln.startswith("KAGGLE_PROFILE "))
    profile = json.loads(line[15:])
    assert [row["audio_s"] for row in profile["items"]] == [90.0, 90.0, 90.0]
    assert profile["spills"] == 0 and profile["memory_plan"]["shm"] == {"outcome": "test"}


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("mount"), PermissionError("not allowed"), TimeoutError("hung")],
)
def test_grow_shm_survives_a_missing_or_refused_mount_binary(monkeypatch, tmp_path, error):
    import collections

    usage = collections.namedtuple("usage", "total used free")
    monkeypatch.setattr(run.shutil, "disk_usage", lambda _p: usage(1 << 26, 0, 1 << 26))

    def boom(*_a, **_k):
        raise error

    monkeypatch.setattr(run.subprocess, "run", boom)
    info = run.grow_shm(4 << 30, tmp_path)
    assert info["outcome"].startswith("refused: ") and info["free_before"] == 1 << 26


def test_a_download_that_fills_tmpfs_is_retried_on_the_disk_not_failed(monkeypatch, tmp_path):
    import errno

    made: list[str] = []

    class Spool:
        def __init__(self, max_size, dir=None):
            self.dir = dir
            self.data = b""
            self.closed = False
            made.append("tmpfs" if dir else "disk")

        def write(self, chunk):
            if self.dir is not None:
                raise OSError(errno.ENOSPC, "No space left on device")
            self.data += chunk

        def seek(self, _n):
            pass

        def close(self):
            self.closed = True

    monkeypatch.setattr(run.tempfile, "SpooledTemporaryFile", Spool)
    monkeypatch.setattr(run, "download_audio", lambda _u, out, _o: out.write(b"audio"))
    blob = run.fetch_audio({"uid": "e", "audio_url": "u"}, [], 1, tmp_path)
    assert made == ["tmpfs", "disk"] and blob.dir is None and blob.data == b"audio"

    # Any other failure is not retried and does not leak the file.
    class Broken(Spool):
        def write(self, chunk):
            raise OSError(errno.EIO, "disk error")

    monkeypatch.setattr(run.tempfile, "SpooledTemporaryFile", Broken)
    made.clear()
    with pytest.raises(OSError, match="disk error"):
        run.fetch_audio({"uid": "e", "audio_url": "u"}, [], 1, tmp_path)
    assert made == ["tmpfs"]


def test_a_failing_probe_leaves_the_decode_thread_running(tmp_path):
    import queue as q

    def probe(_blob):
        raise ModuleNotFoundError("No module named 'av'")

    class Blob(_Blob):
        def seek(self, _n):
            pass

    inbox: q.Queue = q.Queue()
    pf = run.Prefetcher(
        [{"uid": "a", "duration_s": 0}, {"uid": "b", "duration_s": 0}],
        fetch=lambda _i: Blob(),
        decode=_fake_decode,
        dest_dir=tmp_path,
        budget=run.MemoryBudget(10**10),
        inbox=inbox,
        download_threads=1,
        decode_threads=1,
        probe=probe,
    )
    pf.start()
    got = [inbox.get(timeout=5)[0] for _ in range(2)]
    pf.cancel()
    assert got == ["prepared", "prepared"]
