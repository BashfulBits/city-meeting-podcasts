from pathlib import Path

import pytest

import citypods.granicus_stream as relay
from citypods.granicus_proxy import GranicusWorkerFallback
from citypods.http import StopRequested

FILE = f"sanantonio_{'a' * 32}.mp4"
STREAM = (
    "https://archive-stream.granicus.com/OnDemand/_definst_/swagitVideo/"
    f"sanantonio/{FILE}/playlist.m3u8"
)
WORKER = GranicusWorkerFallback("https://proxy.example.com", "token")


def _frame(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def _chunklist(count: int, *, ended: bool = True) -> bytes:
    lines = ["#EXTM3U"]
    for index in range(count):
        lines += ["#EXTINF:6.0,", f"media_{index}.ts"]
    return "\n".join([*lines, *(["#EXT-X-ENDLIST"] if ended else [])]).encode()


class _Response:
    def __init__(self, content=b"", status=200, headers=None):
        self.content, self.status_code, self.headers = content, status, headers or {}

    def iter_content(self, chunk_size):
        return iter([self.content])

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


def _session(monkeypatch, *responses):
    urls, queue = [], list(responses)

    class _Session:
        def get(self, url, **_kwargs):
            urls.append(url)
            return queue.pop(0)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    monkeypatch.setattr(relay, "make_session", _Session)
    monkeypatch.setattr(relay, "_wait", lambda *_a: None)
    return urls


def test_download_joins_batches(monkeypatch, tmp_path):
    urls = _session(
        monkeypatch,
        _Response(_chunklist(31)),
        _Response(b"".join(_frame(b"a") for _ in range(30))),
        _Response(_frame(b"z")),
    )
    dest = tmp_path / "s.ts"

    assert relay.download_stream(WORKER, STREAM, dest) == 186.0
    assert dest.read_bytes() == b"a" * 30 + b"z"
    assert urls[1:] == [
        f"https://proxy.example.com/v1/stream/sanantonio/{FILE}/segments?from=0&count=30",
        f"https://proxy.example.com/v1/stream/sanantonio/{FILE}/segments?from=30&count=1",
    ]


@pytest.mark.parametrize(
    "bad",
    [_frame(b"ab"), _frame(b"ab") + b"\x00\x00\x00\x09cd", b"".join([_frame(b"a")] * 3)],
)
def test_a_cut_off_or_overlong_batch_is_fetched_again(monkeypatch, tmp_path, bad):
    good = _frame(b"ab") + _frame(b"cd")
    _session(monkeypatch, _Response(_chunklist(2)), _Response(bad), _Response(good))
    dest = tmp_path / "s.ts"

    relay.download_stream(WORKER, STREAM, dest)

    assert dest.read_bytes() == b"abcd"


@pytest.mark.parametrize(
    "chunklist", [_chunklist(2, ended=False), _chunklist(2).replace(b"media_1", b"media_7")]
)
def test_an_unexpected_chunklist_is_refused(monkeypatch, tmp_path, chunklist):
    _session(monkeypatch, _Response(chunklist))

    with pytest.raises(relay.StreamRelayError):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")


def test_a_long_pace_delay_defers_and_a_short_one_is_waited_out(monkeypatch, tmp_path):
    short = _Response(status=429, headers={"retry-after": "30"})
    _session(monkeypatch, short, _Response(_chunklist(1)), _Response(_frame(b"a")))
    relay.download_stream(WORKER, STREAM, Path(tmp_path / "s.ts"))

    _session(monkeypatch, _Response(status=429, headers={"retry-after": "7200"}))
    with pytest.raises(StopRequested):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")


def test_repeated_errors_give_up(monkeypatch, tmp_path):
    _session(monkeypatch, *[_Response(status=503)] * 3)

    with pytest.raises(relay.StreamRelayError):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")
