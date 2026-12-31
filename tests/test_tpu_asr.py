"""The TPU transcription engine and worker, with the model and the chip replaced by fakes."""

from __future__ import annotations

import json
import sys
import threading
import types
from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest

from citypods.asr import TranscriptArtifacts, _valid_time
from citypods.compute import tpu_asr
from citypods.compute.external_worker import ClaimDeferred, ExternalWorkerConfig
from citypods.compute.worker_telemetry import ResourceTracker
from citypods.models import Episode
from citypods.ops.workqueue import BUCKET_FEED_VISIBLE, WorkItem
from citypods.stages import _asr_recipe_hash
from citypods.storage import LocalStorage

SR = tpu_asr.SAMPLE_RATE


def test_plan_chunks_splits_long_speech_and_packs_short_spans():
    speech = [{"start": 0, "end": 70 * SR}, {"start": 80 * SR, "end": 85 * SR}]
    plan = tpu_asr.plan_chunks(speech, 30 * SR)
    assert plan == [
        [(0, 30 * SR)],
        [(30 * SR, 60 * SR)],
        [(60 * SR, 70 * SR), (80 * SR, 85 * SR)],
    ]


def test_recording_time_puts_a_join_on_the_right_side_of_the_silence():
    spans = [(0, 10 * SR), (60 * SR, 70 * SR)]
    assert tpu_asr.recording_time(10.0, spans, is_end=True) == 10.0
    assert tpu_asr.recording_time(10.0, spans, is_end=False) == 60.0
    assert tpu_asr.recording_time(12.5, spans, is_end=False) == 62.5
    assert tpu_asr.recording_time(25.0, spans, is_end=True) == 70.0  # past the chunk: clamped


def test_chunk_segments_keeps_every_word_when_counts_disagree():
    spans = [(0, 30 * SR)]
    segments = [
        {"start": 0.0, "end": 2.0, "text": "one two"},
        {"start": 2.0, "end": 4.0, "text": "three"},
    ]
    words = [("one", 0.0, 0.5, 0.9), ("three", 2.5, 3.0, 0.8)]
    out = tpu_asr.chunk_segments(spans, segments, words)
    assert [[w.word.strip() for w in s.words] for s in out] == [["one"], ["three"]]
    assert all(_valid_time(w.start) for s in out for w in s.words)


class _Whisper:
    def __init__(self):
        self.langs = None

    def decode(self, chunks):
        return [np.zeros(3) for _ in chunks]

    def segments(self, ids):
        return [{"start": 0.0, "end": 2.0, "text": "Meeting called to order."}], 50259

    def set_langs(self, langs):
        self.langs = langs

    def word_times(self, chunks, texts):
        return [
            [(word, i * 0.5, i * 0.5 + 0.4, 0.9) for i, word in enumerate(text.split())]
            for text in texts
        ]


def _engine(plan, loads):
    def load(**kwargs):
        loads.append(kwargs)
        return _Whisper()

    audio = np.zeros(120 * SR, np.float32)
    return tpu_asr.TpuAsrEngine(load=load, prepare=lambda _p: tpu_asr.PreparedAudio(audio, plan))


def test_engine_writes_the_production_word_sidecar_in_recording_time(tmp_path):
    loads: list = []
    engine = _engine([[(0, 10 * SR)], [(60 * SR, 70 * SR)]], loads)
    artifacts = engine.transcribe(
        prepared=engine.prepare(tmp_path / "a.m4a"), model="large-v3-turbo", beam_size=1
    )
    engine.transcribe(
        prepared=engine.prepare(tmp_path / "b.m4a"), model="large-v3-turbo", beam_size=1
    )
    assert loads == [{"model": "large-v3-turbo", "beam_size": 1}]
    payload = json.loads(artifacts.words)
    assert payload["basis"] == "served"
    assert [s["start"] for s in payload["segments"]] == [0.0, 60.0]
    assert payload["segments"][1]["words"][0] == {"w": "Meeting", "s": 60.0, "e": 60.4, "p": 0.9}
    assert artifacts.vtt.startswith(b"WEBVTT")
    assert artifacts.coverage == 1.0


def test_engine_refuses_a_second_beam_width_and_unknown_models(tmp_path):
    engine = _engine([], [])
    engine.transcribe(prepared=engine.prepare(tmp_path / "a"), model="large-v3-turbo", beam_size=1)
    with pytest.raises(ValueError, match="loaded for"):
        engine.transcribe(
            prepared=engine.prepare(tmp_path / "a"), model="large-v3-turbo", beam_size=5
        )
    with pytest.raises(ValueError, match="supports"):
        engine.transcribe(prepared=engine.prepare(tmp_path / "a"), model="small", beam_size=1)


# --- worker ------------------------------------------------------------------------------------


def _worker(tmp_path, monkeypatch, uids, *, asr_model="large-v3-turbo"):
    import citypods.compute.external_worker as ew
    import citypods.compute.tpu_asr_worker as tw

    seen: list = []

    class _Engine:
        def prepare(self, path):
            return f"pcm:{path.read_bytes().decode()}"

        def transcribe(self, *, model, beam_size, prepared):
            seen.append((prepared, beam_size))
            return TranscriptArtifacts(
                vtt=b"WEBVTT\n",
                words=json.dumps(
                    {"segments": [{"words": [{"w": "a", "s": 0.0, "e": 1.0}]}]}
                ).encode(),
            )

    storage = LocalStorage(tmp_path / "public", "https://public.invalid")
    worker = tw.ExternalTpuAsrWorker(
        config=ExternalWorkerConfig(backend="gcp-tpu", owner="gcp-tpu:test", max_claims=4),
        site_config={"defaults": {}},
        cities=[],
        state_dir=tmp_path,
        storage=storage,
        engine=_Engine(),
    )
    city = SimpleNamespace(
        asr_model=asr_model,
        asr_compute_type="int8",
        asr_beam_size=1,
        asr_language="en",
        podcast_author="City of X",
    )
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
    records: dict = {}
    monkeypatch.setattr(worker, "_episode_for", lambda i: (city, eps[i.episode_uid], records))
    fetched: list[str] = []

    def _download(url, path):
        name = url.rsplit("/", 1)[1]
        fetched.append(name)
        path.write_bytes(name.encode())

    monkeypatch.setattr(tw, "_download_audio_file", _download)
    monkeypatch.setattr(ew, "_download_audio_file", _download)
    monkeypatch.setattr(ew, "save_records", lambda *a, **k: None)
    monkeypatch.setattr(ew, "push_records_merged", lambda s, d, sources, **k: len(sources))
    items = [
        WorkItem(
            source_key="src",
            episode_uid=u,
            work_class="transcript-asr",
            state="queued",
            priority_bucket=BUCKET_FEED_VISIBLE,
        )
        for u in uids
    ]
    return worker, items, eps, fetched, seen


def test_worker_hands_prefetched_audio_to_the_engine_and_uploads(tmp_path, monkeypatch):
    worker, items, eps, fetched, seen = _worker(tmp_path, monkeypatch, ["u1", "u2"])
    for item in worker._ordered(items):
        assert worker._run_item(item, ResourceTracker()) is False
    worker.close()
    assert sorted(fetched) == ["u1.m4a", "u2.m4a"]  # each downloaded once
    assert sorted(seen) == [("pcm:u1.m4a", 1), ("pcm:u2.m4a", 1)]
    for uid, ep in eps.items():
        city = worker._episode_for(items[0])[0]
        assert ep.transcript_spec_hash == _asr_recipe_hash(city, ep, None), uid
        assert worker.storage.exists(ep.transcript_words_key)


def test_worker_adopts_without_downloading(tmp_path, monkeypatch):
    worker, items, _eps, fetched, seen = _worker(tmp_path, monkeypatch, ["u1"])
    worker._run_item(items[0], ResourceTracker())
    worker._drain_deferred(block=True)
    fetched.clear()
    seen.clear()
    for item in worker._ordered(items):
        assert worker._run_item(item, ResourceTracker()) is True
    worker.close()
    assert fetched == [] and seen == []


def test_the_next_recording_is_claimed_while_the_chip_works(tmp_path, monkeypatch):
    worker, items, eps, _fetched, _seen = _worker(tmp_path, monkeypatch, ["u1", "u2"])
    transcribe, release, started = worker.engine.transcribe, threading.Event(), []

    def slow(**kwargs):
        started.append(kwargs["prepared"])
        assert release.wait(10)
        return transcribe(**kwargs)

    worker.engine.transcribe = slow
    for item in items:  # both return although the first is still on the chip
        assert worker._run_item(item, ResourceTracker()) is False
    assert started in ([], ["pcm:u1.m4a"])  # one at a time on the chip
    assert worker._pending_transcript_records == {}  # nothing is recorded before it is stored
    release.set()
    worker._drain_deferred(block=True)
    assert set(worker._pending_transcript_records["src"]) == {"u1", "u2"}
    assert all(ep.transcript_words_key for ep in eps.values())
    assert len(worker._chip_gaps) == 1
    worker.close()


@pytest.mark.parametrize(
    ("words", "reason"),
    [({"segments": []}, "no-speech"), ({"segments": [{"words": [{"w": "a"}]}]}, "invalid-words")],
)
def test_a_refused_transcript_is_recorded_and_handed_back(tmp_path, monkeypatch, words, reason):
    from citypods.compute import deferred_work

    worker, items, eps, *_ = _worker(tmp_path, monkeypatch, ["u1"])
    handed_back: list = []
    monkeypatch.setattr(
        deferred_work.work_leases, "abandon", lambda *a, **k: handed_back.append(k["owner"])
    )
    worker.engine.transcribe = lambda **k: TranscriptArtifacts(
        vtt=b"WEBVTT\n", words=json.dumps({"schema": "2", **words}).encode()
    )
    worker._claim_owner_by_uid[("src", "u1")] = "owner"
    worker._run_item(items[0], ResourceTracker())
    worker._drain_deferred(block=True)
    ep = eps["u1"]
    assert handed_back == ["owner"] and worker._deferred_requeued == 1
    assert not ep.transcript_key and not list(worker.storage.list_objects("transcripts/"))
    if reason == "no-speech":
        assert ep.transcript_media_error == "no-speech"
    else:
        assert ep.transcript_invalid_words_attempts == 1
    worker.close()


def test_worker_defers_a_model_it_does_not_have(tmp_path, monkeypatch):
    worker, items, *_ = _worker(tmp_path, monkeypatch, ["u1"], asr_model="small")
    with pytest.raises(ClaimDeferred):
        worker._run_item(items[0], ResourceTracker())
    worker.close()


def test_loading_compiles_the_decoder_and_the_alignment(monkeypatch):
    """Compiled at the first recording instead, the decoder ran a VM out of memory."""
    calls = []

    class Whisper:
        def __init__(self, **options):
            calls.append(("load", options["num_beams"]))

        def decode(self, chunks):
            calls.append(("decode", [len(c) for c in chunks]))

        def warm_align(self):
            calls.append(("align",))

    module = types.ModuleType("whisper_tpu")
    module.TpuWhisper = Whisper
    monkeypatch.setitem(sys.modules, "whisper_tpu", module)
    monkeypatch.setattr(sys, "path", list(sys.path))
    tpu_asr._load_whisper(model="large-v3-turbo", beam_size=5)
    assert calls == [("load", 5), ("decode", [480000]), ("align",)]
