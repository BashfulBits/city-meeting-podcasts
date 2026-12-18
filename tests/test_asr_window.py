"""``asr.transcribe_window``: the sequential re-decode the stored-transcript audit relies on."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from citypods import asr
from citypods.security import SecurityError


class FakeModel:
    def __init__(self):
        self.calls = []

    def transcribe(self, path, **kwargs):
        self.calls.append((path, kwargs))
        word = SimpleNamespace(word=" Aye.", start=1.0, end=1.5, probability=0.9)
        return [SimpleNamespace(start=1.0, end=1.5, text=" Aye.", words=[word])], None


@pytest.fixture
def ffmpeg(monkeypatch):
    runs = []

    def run(cmd, **kwargs):
        runs.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return runs


def test_a_local_file_is_cut_with_the_window_and_timestamps_are_shifted(ffmpeg):
    model = FakeModel()
    [seg] = asr.transcribe_window("/audio/a.m4a", 100.0, 160.0, model, "int8", 2)
    cmd, kwargs = ffmpeg[0]
    assert cmd[cmd.index("-ss") + 1] == "100.000" and cmd[cmd.index("-t") + 1] == "60.000"
    assert "-protocol_whitelist" not in cmd  # nothing remote to fetch
    assert kwargs["timeout"] == asr._WINDOW_CUT_TIMEOUT_S
    assert (seg.start, seg.end) == (101.0, 101.5)  # the decoder saw a clip starting at zero
    assert seg.words[0].start == 101.0
    decode = model.calls[0][1]
    assert decode["condition_on_previous_text"] is False
    assert decode["hallucination_silence_threshold"] == asr._HALLUCINATION_SILENCE_S


def test_a_hosted_file_is_gated_whitelisted_and_has_network_deadlines(ffmpeg, monkeypatch):
    checked = []
    monkeypatch.setattr(
        "citypods.security.validate_source_url", lambda url, **kw: checked.append((url, kw))
    )
    asr.transcribe_window("https://cdn.example/a.m4a", 0.0, 30.0, FakeModel(), "int8", 2)
    assert checked == [("https://cdn.example/a.m4a", {"resolve": True})]
    cmd, kwargs = ffmpeg[0]
    assert cmd[cmd.index("-protocol_whitelist") + 1] == "https,tcp,tls,crypto"
    assert cmd[cmd.index("-rw_timeout") + 1] == "30000000"
    assert kwargs["timeout"] == asr._WINDOW_CUT_TIMEOUT_S


@pytest.mark.parametrize(
    "url", ["http://cdn.example/a.m4a", "file:///etc/passwd", "ftp://cdn.example/a.m4a"]
)
def test_a_remote_source_that_is_not_a_safe_https_url_is_refused_before_ffmpeg(ffmpeg, url):
    with pytest.raises(SecurityError):
        asr.transcribe_window(url, 0.0, 30.0, FakeModel(), "int8", 2)
    assert ffmpeg == []


def test_a_stalled_download_fails_the_window_instead_of_hanging(monkeypatch):
    def hang(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", hang)
    with pytest.raises(subprocess.TimeoutExpired):
        asr.transcribe_window("/audio/a.m4a", 0.0, 30.0, FakeModel(), "int8", 2)


def test_an_empty_or_inverted_window_is_rejected(ffmpeg):
    for start, end in ((10.0, 10.0), (30.0, 10.0), (-1.0, 10.0)):
        with pytest.raises(ValueError):
            asr.transcribe_window("/audio/a.m4a", start, end, FakeModel(), "int8", 2)
    assert ffmpeg == []
