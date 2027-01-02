import subprocess
from pathlib import Path

import pytest
import requests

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

    monkeypatch.setattr(relay, "make_session", lambda **_kw: _Session())
    monkeypatch.setattr(relay, "_wait", lambda *_a: None)
    return urls


def test_download_joins_batches(monkeypatch, tmp_path):
    urls = _session(
        monkeypatch,
        _Response(_chunklist(16)),
        _Response(b"".join(_frame(b"a") for _ in range(15))),
        _Response(_frame(b"z")),
    )
    dest = tmp_path / "s.ts"

    assert relay.download_stream(WORKER, STREAM, dest) == 96.0
    assert dest.read_bytes() == b"a" * 15 + b"z"
    assert urls[1:] == [
        f"https://proxy.example.com/v1/stream/sanantonio/{FILE}/segments?from=0&count=15",
        f"https://proxy.example.com/v1/stream/sanantonio/{FILE}/segments?from=15&count=1",
    ]


@pytest.mark.parametrize(
    "bad",
    [_frame(b"ab"), _frame(b"ab") + b"\x00\x00\x00\x09cd"],
)
def test_a_cut_off_batch_is_halved_and_retried(monkeypatch, tmp_path, bad):
    urls = _session(
        monkeypatch,
        _Response(_chunklist(2)),
        _Response(bad),
        _Response(_frame(b"ab")),
        _Response(_frame(b"cd")),
    )
    dest = tmp_path / "s.ts"

    relay.download_stream(WORKER, STREAM, dest)

    assert dest.read_bytes() == b"abcd"
    assert [u.split("/")[-1] for u in urls[1:]] == [
        "segments?from=0&count=2",
        "segments?from=0&count=1",
        "segments?from=1&count=1",
    ]


def test_an_overlong_batch_is_fetched_again(monkeypatch, tmp_path):
    good = _frame(b"ab") + _frame(b"cd")
    _session(
        monkeypatch,
        _Response(_chunklist(2)),
        _Response(b"".join([_frame(b"a")] * 3)),
        _Response(good),
    )
    dest = tmp_path / "s.ts"

    relay.download_stream(WORKER, STREAM, dest)

    assert dest.read_bytes() == b"abcd"


def test_a_single_cut_off_segment_retries_before_giving_up(monkeypatch, tmp_path):
    _session(monkeypatch, _Response(_chunklist(1)), *[_Response(_frame(b"a")[:2])] * 3)

    with pytest.raises(relay.StreamRelayError, match=r"cut off \(segments\?from=0&count=1\)"):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")


def test_a_chunked_encoding_error_halves_multi_segment_batch(monkeypatch, tmp_path):
    class _ChunkedDropResponse(_Response):
        def iter_content(self, chunk_size):
            raise requests.exceptions.ChunkedEncodingError("connection broken")

    urls = _session(
        monkeypatch,
        _Response(_chunklist(2)),
        _ChunkedDropResponse(),
        _Response(_frame(b"ab")),
        _Response(_frame(b"cd")),
    )
    dest = tmp_path / "s.ts"

    relay.download_stream(WORKER, STREAM, dest)

    assert dest.read_bytes() == b"abcd"
    assert [u.split("/")[-1] for u in urls[1:]] == [
        "segments?from=0&count=2",
        "segments?from=0&count=1",
        "segments?from=1&count=1",
    ]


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


def test_short_pace_delays_do_not_add_up_without_limit(monkeypatch, tmp_path):
    short = _Response(status=429, headers={"retry-after": "250"})
    _session(monkeypatch, short, short, short)

    with pytest.raises(StopRequested):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")


def test_repeated_errors_give_up(monkeypatch, tmp_path):
    _session(monkeypatch, *[_Response(status=503)] * 3)

    with pytest.raises(relay.StreamRelayError):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")


def test_stop_is_honoured_while_a_body_is_arriving(monkeypatch, tmp_path):
    _session(monkeypatch, _Response(_chunklist(1)))
    calls = iter([False])

    with pytest.raises(StopRequested):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts", stop=lambda: next(calls, True))


def test_a_request_error_keeps_the_worker_host_out_of_the_message(monkeypatch, tmp_path):
    class _Session:
        def get(self, url, **_kwargs):
            raise requests.ConnectionError(f"failed to reach {url}")

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    monkeypatch.setattr(relay, "make_session", lambda **_kw: _Session())
    monkeypatch.setattr(relay, "_wait", lambda *_a: None)

    with pytest.raises(relay.StreamRelayError) as caught:
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")

    assert "proxy.example.com" not in str(caught.value)


def test_a_stream_over_the_size_cap_is_its_own_error(monkeypatch, tmp_path):
    _session(monkeypatch, _Response(_chunklist(1)), _Response(_frame(b"abcd")))

    with pytest.raises(relay.StreamTooLargeError):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts", max_bytes=3)


@pytest.mark.parametrize(
    ("playlist", "decoded", "taken", "short"),
    [
        (1800.0, 1800.0, True, True),  # the whole playlist, short of the declared meeting
        (7200.0, 7200.0, True, False),
        (7200.0, 3599.0, False, False),  # segments that do not decode
        (7200.0, None, False, False),
    ],
)
def test_source_cache_takes_a_refused_stream_from_the_relay(
    monkeypatch, tmp_path, playlist, decoded, taken, short
):
    import citypods.media as media

    monkeypatch.setenv("GRANICUS_PROXY_BASE_URL", "https://proxy.example.com")
    monkeypatch.setenv("GRANICUS_PROXY_TOKEN", "token")
    monkeypatch.setattr("citypods.granicus_proxy.validate_source_url", lambda *_a, **_k: None)

    def _ffmpeg(cmd, *, phase, **_kwargs):
        if phase == "source-cache":
            raise subprocess.CalledProcessError(8, cmd, stderr=b"Server returned 403 Forbidden")
        Path(cmd[-1]).write_bytes(b"audio")

    def _download(_fallback, _url, raw, **_kwargs):
        raw.write_bytes(b"ts")
        return playlist

    # The removal probe after a failed fetch would otherwise reach the real host.
    monkeypatch.setattr(media, "source_media_is_gone", lambda *_a, **_k: False)
    monkeypatch.setattr(media, "_run_ffmpeg_guarded", _ffmpeg)
    monkeypatch.setattr(media, "download_stream", _download)
    monkeypatch.setattr(media, "_decoded_audio_secs", lambda *_a, **_k: decoded)

    with media.SourceCache() as cache:
        if taken:
            assert cache.get_or_fetch("uid", STREAM, expected_duration=7200.0) is not None
        else:  # a 403 with nothing fetched is a throttle, retried later
            with pytest.raises(media.RateLimitedMediaFetchError):
                cache.get_or_fetch("uid", STREAM, expected_duration=7200.0)
        assert cache.is_verified_whole("uid") is taken
        assert cache.is_verified_short("uid") is short
        assert not list(Path(cache._tmpdir.name).glob("*.ts"))


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (STREAM, True),
        (STREAM.replace("archive-stream", "elsewhere"), False),
        (STREAM.replace("/sanantonio/", "/austintx/"), False),
        ("https://archive-stream.granicus.com/x/playlist.m3u8", False),
    ],
)
def test_only_streams_the_worker_serves_are_relayable(url, expected):
    assert relay.relayable(url) is expected


def test_oversized_batch_is_halved_and_retried_immediately(monkeypatch, tmp_path):
    """A batch exceeding the byte cap halves without burning 3 retries."""
    from citypods.security import SecurityError

    monkeypatch.setattr(relay, "_MAX_BATCH_BYTES", 10)
    urls = _session(
        monkeypatch,
        _Response(_chunklist(3)),
        _Response(_frame(b"12345") + _frame(b"67890") + _frame(b"x")),  # 23 bytes > 10
        _Response(_frame(b"12345")),  # halved to 1: 9 bytes <= 10
        _Response(_frame(b"67890")),
        _Response(_frame(b"x")),
    )
    dest = tmp_path / "s.ts"

    assert relay.download_stream(WORKER, STREAM, dest) == 18.0
    assert dest.read_bytes() == b"1234567890x"
    assert [u.split("/")[-1] for u in urls[1:]] == [
        "segments?from=0&count=3",
        "segments?from=0&count=1",
        "segments?from=1&count=1",
        "segments?from=2&count=1",
    ]

    # SecurityError from _CappedRaw also halves immediately.
    class _Session:
        def __init__(self):
            self.calls = 0

        def get(self, url, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                return _Response(_chunklist(2))
            if self.calls == 2:
                raise SecurityError("response exceeds cap")
            return _Response(_frame(b"a") if "from=0" in url else _frame(b"b"))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    monkeypatch.setattr(relay, "make_session", lambda **_kw: _Session())
    dest2 = tmp_path / "s2.ts"
    relay.download_stream(WORKER, STREAM, dest2)
    assert dest2.read_bytes() == b"ab"


def test_single_segment_over_batch_cap_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(relay, "_MAX_BATCH_BYTES", 4)
    _session(monkeypatch, _Response(_chunklist(1)), _Response(_frame(b"12345")))

    with pytest.raises(relay.StreamRelayError, match=r"segments\?from=0&count=1"):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")


def test_error_messages_name_the_failing_endpoint(monkeypatch, tmp_path):
    _session(monkeypatch, *[_Response(status=404)] * 3)
    with pytest.raises(relay.StreamRelayError, match=r"404 \(chunklist\)"):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")

    _session(monkeypatch, _Response(_chunklist(2)), *[_Response(status=404)] * 3)
    with pytest.raises(relay.StreamRelayError, match=r"404 \(segments\?from=0&count=2\)"):
        relay.download_stream(WORKER, STREAM, tmp_path / "s.ts")
