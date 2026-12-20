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
