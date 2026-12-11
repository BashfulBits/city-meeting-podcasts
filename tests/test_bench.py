"""Unit tests for citypods/bench.py (the asr-bench diagnostic command)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
import requests

from citypods.bench import _get_ref_text
from citypods.models import City, Episode


def _ep(**overrides):
    base = dict(
        guid="g1",
        title="Meeting",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://x/v.mp4",
        transcript_hosted_url="https://cdn/t.vtt",
        transcript_format="vtt",
    )
    base.update(overrides)
    return Episode(**base)


class _FakeResponse:
    def __init__(self, status_code=200, content=b""):
        self.status_code = status_code
        self.content = content


@contextmanager
def _fake_session(response=None, exc=None):
    class _Session:
        def get(self, url, timeout=30):
            if exc is not None:
                raise exc
            return response

    yield _Session()


def test_returns_none_without_hosted_transcript():
    ep = _ep(transcript_hosted_url=None)
    assert _get_ref_text(ep) is None


def test_returns_stripped_text_for_txt_format(monkeypatch):
    ep = _ep(transcript_format="txt")
    monkeypatch.setattr(
        "citypods.http.make_session",
        lambda: _fake_session(_FakeResponse(200, b"  hello world  \n")),
    )
    assert _get_ref_text(ep) == "hello world"


def test_returns_none_on_non_200_status(monkeypatch):
    ep = _ep()
    monkeypatch.setattr(
        "citypods.http.make_session", lambda: _fake_session(_FakeResponse(404, b""))
    )
    assert _get_ref_text(ep) is None


def test_request_exception_returns_none_instead_of_propagating(monkeypatch):
    # The one real failure mode this function should swallow: a network-level fetch failure.
    monkeypatch.setattr(
        "citypods.http.make_session",
        lambda: _fake_session(exc=requests.ConnectionError("boom")),
    )
    assert _get_ref_text(_ep()) is None


def test_non_request_exception_propagates_instead_of_being_swallowed(monkeypatch):
    # CR2-CP-42: a bare `except Exception` used to swallow this identically to "no transcript" —
    # a bug unrelated to the network fetch must now surface instead of vanishing silently.
    monkeypatch.setattr(
        "citypods.http.make_session",
        lambda: _fake_session(exc=RuntimeError("unexpected bug")),
    )
    with pytest.raises(RuntimeError, match="unexpected bug"):
        _get_ref_text(_ep())


def test_vtt_timestamp_coverage_measures_timed_cue_spans():
    """Timestamp coverage is the share of the timeline inside timed cues, not the cue count."""
    from citypods.bench import _vtt_timestamp_coverage

    vtt = (
        b"WEBVTT\n\n00:00:00.000 --> 00:00:30.000\nhello\n\n00:01:00.000 --> 00:01:30.000\nworld\n"
    )
    assert _vtt_timestamp_coverage(vtt, 120.0) == pytest.approx(0.5)
    assert _vtt_timestamp_coverage(vtt, 0.0) == 0.0
    assert _vtt_timestamp_coverage(b"WEBVTT\n\n", 120.0) == 0.0


def test_download_hosted_audio_public_alias_matches_internal_helper():
    # CR2-CP-39: bench.py must not import stages._download_audio directly across the module
    # boundary — a public alias exists for exactly this cross-module use.
    from citypods import stages

    assert stages.download_hosted_audio is stages._download_audio


def test_run_bench_compares_sequential_and_batched(monkeypatch, tmp_path, capsys):
    """The batching canary must run both paths against the same audio and reference."""
    from citypods.asr import TranscriptArtifacts
    from citypods.bench import run_bench

    city = City(
        slug="test-city",
        city_entity="test-city",
        provider="granicus",
        source={"feed_url": "https://test.example/feed", "body": "City Council"},
        podcast_title="Test City: Council",
        podcast_description="Meetings.",
        podcast_author="City of Test, TX",
        podcast_email="",
    )
    episode = _ep(hosted_audio_url="https://x/a.m4a")
    batches: list[int | None] = []

    monkeypatch.setattr("citypods.text_metrics.require_jiwer", lambda: None)
    monkeypatch.setattr("citypods.text_metrics.wer_cer", lambda _ref, _hyp: {"wer": 0.1})
    monkeypatch.setattr("citypods.config.load_site_config", lambda _path: {})
    monkeypatch.setattr("citypods.config.load_city_configs", lambda _path, _defaults: [city])
    monkeypatch.setattr("citypods.state.resolve_state_dir", lambda _config, _output: tmp_path)
    monkeypatch.setattr("citypods.records.load_records", lambda _path, _source: {"uid": {}})
    monkeypatch.setattr("citypods.records.record_to_episode", lambda _rec: episode)
    monkeypatch.setattr("citypods.bench._get_ref_text", lambda _ep: "hello world")
    monkeypatch.setattr("citypods.bench.episode_duration_hours", lambda _ep: (1.0, "test"))

    @contextmanager
    def _fake_audio(_url):
        yield tmp_path / "a.m4a"

    monkeypatch.setattr("citypods.stages.download_hosted_audio", _fake_audio)

    loaded = object()
    model_calls: list[dict] = []

    def _load_model(*args, **kwargs):
        model_calls.append({"args": args, "kwargs": kwargs})
        return loaded

    def _transcribe(*_args, **kwargs):
        batches.append(kwargs["batch_size"])
        return TranscriptArtifacts(
            vtt=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello world\n",
            words=b"{}",
        )

    monkeypatch.setattr("citypods.asr.load_model", _load_model)
    monkeypatch.setattr("citypods.asr.transcribe", _transcribe)

    rc = run_bench(
        "test-city",
        "uid",
        ["large-v3-turbo"],
        device="cuda",
        batch_sizes=[0, 8],
        vtt_dir=str(tmp_path / "vtts"),
    )

    assert rc == 0
    assert batches == [0, 8]
    assert len(model_calls) == 1
    assert model_calls[0]["kwargs"]["device"] == "cuda"
    output = capsys.readouterr().out
    assert "Batch" in output
    assert "Cov" in output
    assert "8  " in output
    assert "Recommended (best WER): large-v3-turbo with batch_size=0" in output
    assert "Fastest: large-v3-turbo" in output
    # --vtt-dir keeps each config's cues so an offline judge (H15 L2 CTC) can score them.
    assert (tmp_path / "vtts" / "large-v3-turbo-b8.vtt").read_bytes().startswith(b"WEBVTT")


def test_reference_file_is_scored_instead_of_the_stored_transcript(monkeypatch, tmp_path, capsys):
    """A gold/held-out reference file must replace the provider transcript, not be ignored."""
    from citypods.asr import TranscriptArtifacts
    from citypods.bench import run_bench
    from citypods.models import City

    city = City(
        slug="test-city",
        city_entity="test-city",
        provider="granicus",
        source={"feed_url": "https://test.example/feed", "body": "City Council"},
        podcast_title="Test City: Council",
        podcast_description="Meetings.",
        podcast_author="City of Test, TX",
        podcast_email="",
    )
    episode = _ep(hosted_audio_url="https://x/a.m4a")
    reference = tmp_path / "gold.txt"
    reference.write_text("gold reference text\n", encoding="utf-8")
    scored: list[tuple[str, str]] = []

    def _get_ref_text(_ep):
        raise AssertionError("the stored transcript must not be fetched when a file is given")

    @contextmanager
    def _fake_audio(_url):
        yield tmp_path / "a.m4a"

    monkeypatch.setattr("citypods.text_metrics.require_jiwer", lambda: None)
    monkeypatch.setattr(
        "citypods.text_metrics.wer_cer",
        lambda ref, hyp: scored.append((ref, hyp)) or {"wer": 0.0},
    )
    monkeypatch.setattr("citypods.config.load_site_config", lambda _path: {})
    monkeypatch.setattr("citypods.config.load_city_configs", lambda _path, _defaults: [city])
    monkeypatch.setattr("citypods.state.resolve_state_dir", lambda _config, _output: tmp_path)
    monkeypatch.setattr("citypods.records.load_records", lambda _path, _source: {"uid": {}})
    monkeypatch.setattr("citypods.records.record_to_episode", lambda _rec: episode)
    monkeypatch.setattr("citypods.bench._get_ref_text", _get_ref_text)
    monkeypatch.setattr("citypods.bench.episode_duration_hours", lambda _ep: (1.0, "test"))
    monkeypatch.setattr("citypods.stages.download_hosted_audio", _fake_audio)
    monkeypatch.setattr("citypods.asr.load_model", lambda *_a, **_k: object())
    monkeypatch.setattr(
        "citypods.asr.transcribe",
        lambda *_a, **_k: TranscriptArtifacts(
            vtt=b"WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nhello\n", words=b"{}"
        ),
    )

    rc = run_bench("test-city", "uid", ["large-v3-turbo"], reference_file=str(reference))

    assert rc == 0
    assert scored and scored[0][0] == "gold reference text"
    assert "from --reference-file gold.txt" in capsys.readouterr().out


def test_missing_episode_preview_is_limited_to_first_five_uids(capsys, monkeypatch, tmp_path):
    """The diagnostic preview needs only a bounded prefix of a large record mapping."""
    from citypods.bench import run_bench

    city = City(
        slug="test-city",
        city_entity="test-city",
        provider="granicus",
        source={"feed_url": "https://test.example/feed", "body": "City Council"},
        podcast_title="Test City: Council",
        podcast_description="Meetings.",
        podcast_author="City of Test, TX",
        podcast_email="",
    )
    records = {f"uid-{index}": {} for index in range(6)}
    monkeypatch.setattr("citypods.text_metrics.require_jiwer", lambda: None)
    monkeypatch.setattr("citypods.config.load_site_config", lambda _path: {})
    monkeypatch.setattr("citypods.config.load_city_configs", lambda _path, _defaults: [city])
    monkeypatch.setattr("citypods.state.resolve_state_dir", lambda _config, _output: tmp_path)
    monkeypatch.setattr("citypods.records.load_records", lambda _path, _source: records)

    assert run_bench("test-city", "missing", ["base.en"]) == 1

    output = capsys.readouterr().out
    assert "Available UIDs in this source: uid-0, uid-1, uid-2, uid-3, uid-4 ..." in output
    assert "uid-5" not in output
