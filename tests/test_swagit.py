"""Unit tests for the Swagit adapter."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from citypods.bodies import filter_by_body
from citypods.feeds import build_rss
from citypods.granicus_proxy import GranicusWorkerFallback
from citypods.models import City
from citypods.providers.base import ProviderError
from citypods.providers.swagit import (
    MAX_ARCHIVE_PAGES,
    SwagitProvider,
    TranscriptProbe,
    _page_count,
    parse_list,
)
from citypods.records import assign_uids
from citypods.security import SecurityError
from tests.conftest import fixture_bytes

ORIGIN = "https://dallastx.new.swagit.com"

SAMPLE = b"""
<table>
<tr><td><a target="_blank" href="/videos/100">City Council Agenda Meetings</a></td>
    <td nowrap> May 27, 2026 </td><td>02h</td></tr>
<tr><td><a target="_blank" href="/videos/101">Board of Adjustments: Panel A</a></td>
    <td nowrap> May 26, 2026 </td><td>01h</td></tr>
<tr><td><a target="_blank" href="/videos/102">City Council Agenda Meetings</a></td>
    <td nowrap> Apr 22, 2026 </td><td>03h</td></tr>
</table>
"""


@pytest.fixture(autouse=True)
def _bypass_proxy_transport_ssrf(monkeypatch):
    """Provider tests use fake sessions; proxy URL/SSRF behavior has its own focused suite."""
    monkeypatch.setattr("citypods.swagit_proxy.validate_source_url", lambda *a, **kw: None)


V3_SAMPLE = (
    b"<table>\n"
    b'<tr> <td> <a target="_blank" href="/videos/4154">'
    b"City Council Meeting - December 13, 2007</a> "
    b"<br/>Dec 12, 2007 </td> <td>09h 00m<br/>1 items</td> </tr>\n"
    b'<tr> <td> <a target="_blank" href="/videos/4508">'
    b"City Council A Session on 2015-12-17 9:00 AM</a> "
    b"<br/>Dec 17, 2015 </td> <td>10h 00m<br/>342 items</td> </tr>\n"
    b"</table>\n"
)


def test_parse_legacy_v3_rows_reads_date_after_anchor():
    eps = parse_list(V3_SAMPLE, "https://sanantoniotx.v3.swagit.com")

    assert [e.guid for e in eps] == ["4154", "4508"]
    ep = eps[0]
    assert ep.body == "City Council Meeting - December 13, 2007"
    assert ep.title == "City Council Meeting - December 13, 2007 – Dec 12, 2007"
    assert ep.published.year == 2007 and ep.published.month == 12 and ep.published.day == 12
    assert ep.media_kind == "hls"
    assert ep.video_url == "https://sanantoniotx.v3.swagit.com/videos/4154/download"
    assert ep.links == {"canonical_video": "https://sanantoniotx.v3.swagit.com/videos/4154"}


def test_fetch_episodes_paginates_legacy_year_urls(monkeypatch):
    import citypods.providers.swagit as sw

    first = b"""
    <ul><li><a href="/city-council?page=2&amp;year=2008">2</a></li></ul>
    <table><tr><td><a href="/videos/4167">City Council Meeting - December 11, 2008</a>
        <br/>Dec 10, 2008 </td><td>09h</td></tr></table>
    """
    second = b"""
    <table><tr><td><a href="/videos/4166">City Council Meeting - December 4, 2008</a>
        <br/>Dec 03, 2008 </td><td>09h</td></tr></table>
    """
    requested = []

    class FakeResp:
        status_code = 200

        def __init__(self, content):
            self.content = content

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, allow_redirects=True):
            requested.append(url)
            return FakeResp(first if url.endswith("year=2008") else second)

    monkeypatch.setattr("citypods.swagit_proxy.validate_source_url", lambda *a, **kw: None)
    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    eps = SwagitProvider().fetch_episodes(
        {"list_url": "https://sanantoniotx.v3.swagit.com/city-council?year=2008"}
    )

    assert [e.guid for e in eps] == ["4167", "4166"]
    assert requested == [
        "https://sanantoniotx.v3.swagit.com/city-council?year=2008",
        "https://sanantoniotx.v3.swagit.com/city-council?year=2008&page=2",
    ]


def test_parse_sets_body_and_media():
    eps = parse_list(SAMPLE, ORIGIN)
    assert [e.guid for e in eps] == ["100", "101", "102"]  # all bodies returned
    ep = eps[0]
    assert ep.body == "City Council Agenda Meetings"
    assert ep.media_kind == "hls"
    assert ep.video_url == f"{ORIGIN}/videos/100/download"
    # canonical_video points at the human watch page, not the expiring download endpoint
    assert ep.links == {"canonical_video": f"{ORIGIN}/videos/100"}
    assert ep.published.year == 2026 and ep.published.month == 5


def test_parse_list_retains_relative_first_party_agenda_and_minutes_links():
    page = b"""
    <table><tr>
      <td><a href="videos/100">City Council Agenda Meetings</a></td>
      <td nowrap> May 27, 2026 </td>
      <td><a href="videos/100/agenda">Agenda</a>
          <a href="/videos/100/minutes">Minutes</a></td>
    </tr></table>
    """

    ep = parse_list(page, ORIGIN)[0]

    assert ep.links == {
        "canonical_video": f"{ORIGIN}/videos/100",
        "agenda": f"{ORIGIN}/videos/100/agenda",
        "minutes": f"{ORIGIN}/videos/100/minutes",
    }


def test_parse_list_leaves_missing_document_links_absent():
    ep = parse_list(SAMPLE, ORIGIN)[0]

    assert "agenda" not in ep.links
    assert "minutes" not in ep.links


def test_generic_body_filter():
    eps = parse_list(SAMPLE, ORIGIN)
    assert [e.guid for e in filter_by_body(eps, "City Council Agenda Meetings")] == ["100", "102"]
    assert [e.guid for e in filter_by_body(eps, "Board of Adjustments")] == ["101"]


def test_validate_requires_list_url_or_list_urls():
    p = SwagitProvider()
    with pytest.raises(ValueError):
        p.validate({"body": "x"})
    p.validate({"list_url": "x"})  # body is optional (combined feeds omit it)
    p.validate({"list_url": "x", "body": "y"})
    p.validate({"list_urls": ["x", "y"]})


def test_fetch_episodes_merges_and_dedups_multiple_list_urls(monkeypatch):
    import citypods.providers.swagit as sw

    page_a = SAMPLE  # guids 100, 101, 102
    page_b = b"""
    <table>
    <tr><td><a href="/videos/102">City Council Agenda Meetings</a></td>
        <td nowrap> Apr 22, 2026 </td><td><a href="/videos/102/agenda">Agenda</a>
        <a href="/videos/102/minutes">Minutes</a></td></tr>
    <tr><td><a href="/videos/200">City Council Work Session</a></td>
        <td nowrap> May 28, 2026 </td><td>01h</td></tr>
    </table>
    """

    class FakeResp:
        def __init__(self, content):
            self.status_code = 200
            self.content = content

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, allow_redirects=True):
            return FakeResp(page_a if url == f"{ORIGIN}/a" else page_b)

    monkeypatch.setattr("citypods.swagit_proxy.validate_source_url", lambda *a, **kw: None)
    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    eps = SwagitProvider().fetch_episodes({"list_urls": [f"{ORIGIN}/a", f"{ORIGIN}/b"]})
    assert [e.guid for e in eps] == ["100", "101", "102", "200"]  # 102 deduped
    assert eps[2].links["agenda"] == f"{ORIGIN}/videos/102/agenda"
    assert eps[2].links["minutes"] == f"{ORIGIN}/videos/102/minutes"


def test_fetch_episodes_follows_archive_pagination_and_dedups(monkeypatch):
    import citypods.providers.swagit as sw

    page_one = b"""
    <ul><li><a href=\"/archive?page=2\">2</a></li><li><a href=\"/archive?page=3\">3</a></li></ul>
    <table><tr><td><a href=\"/videos/300\">Board A</a></td>
        <td nowrap> May 27, 2026 </td></tr></table>
    """
    page_two = b"""
    <table><tr><td><a href=\"/videos/301\">Board A</a></td>
        <td nowrap> May 20, 2026 </td></tr></table>
    """
    page_three = b"""
    <table><tr><td><a href=\"/videos/300\">Board A</a></td>
        <td nowrap> May 27, 2026 </td></tr></table>
    """

    class FakeResp:
        status_code = 200

        def __init__(self, content):
            self.content = content

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, allow_redirects=True):
            return FakeResp(
                {
                    f"{ORIGIN}/archive": page_one,
                    f"{ORIGIN}/archive?page=2": page_two,
                    f"{ORIGIN}/archive?page=3": page_three,
                }[url]
            )

    monkeypatch.setattr("citypods.swagit_proxy.validate_source_url", lambda *a, **kw: None)
    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    eps = SwagitProvider().fetch_episodes({"list_url": f"{ORIGIN}/archive"})

    assert [ep.guid for ep in eps] == ["300", "301"]


def test_page_count_rejects_implausibly_large_archive():
    with pytest.raises(ProviderError, match="implausible page count"):
        _page_count(f'<a href="/archive?page={MAX_ARCHIVE_PAGES + 1}">last</a>'.encode())


def test_paginated_feed_projection_snapshot():
    page = b"""
    <table>
      <tr><td><a href="/videos/300">Board A</a></td><td nowrap> May 27, 2026 </td></tr>
      <tr><td><a href="/videos/301">Board A</a></td><td nowrap> May 20, 2026 </td></tr>
    </table>
    """
    episodes = parse_list(page, ORIGIN)
    for index, episode in enumerate(episodes):
        episode.hosted_audio_url = f"https://cdn.example.gov/{index}.m4a"
    city = City(
        slug="swagit-pagination",
        provider="swagit",
        source={"list_url": f"{ORIGIN}/archive"},
        podcast_title="Swagit Pagination",
        podcast_author="City",
        podcast_email="",
        podcast_description="Test",
        state="TX",
    )
    assign_uids(city, episodes)
    generated = build_rss(city, episodes, "audio", "https://podcasts.example.gov")
    snapshot = Path(__file__).parent / "snapshots" / "swagit-pagination_audio.xml"
    assert generated == snapshot.read_text(encoding="utf-8")


class _Resp:
    def __init__(self, status, location=None):
        self.status_code = status
        self.headers = {"Location": location} if location else {}


class _Session:
    def __init__(self, resp):
        self._resp = resp

    def get(self, url, timeout=None, allow_redirects=True):
        return self._resp

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_resolve_follows_download_redirect(monkeypatch):
    presigned = "https://granicus-aasmp-swagit-video.s3.amazonaws.com/dallastx/abc.mp4?X-Amz=1"
    monkeypatch.setattr(
        "citypods.providers.swagit.make_session", lambda: _Session(_Resp(302, presigned))
    )
    validated = []
    monkeypatch.setattr(
        "citypods.providers.swagit.validate_source_url",
        lambda *a, **kw: validated.append((a, kw)),
    )
    eps = parse_list(SAMPLE, ORIGIN)
    assert SwagitProvider().resolve_media_url(eps[0], {}) == presigned
    # A redirect Location header is validated before being handed back, the same gate
    # Granicus's resolve_media_url has (CR-CP-35).
    assert validated == [((presigned,), {"resolve": True})]


def test_resolve_rejects_blocked_redirect_url(monkeypatch):
    presigned = "https://granicus-aasmp-swagit-video.s3.amazonaws.com/dallastx/abc.mp4?X-Amz=1"
    monkeypatch.setattr(
        "citypods.providers.swagit.make_session", lambda: _Session(_Resp(302, presigned))
    )

    def _reject(*_a, **_kw):
        raise SecurityError("blocked")

    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", _reject)
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(SecurityError):
        SwagitProvider().resolve_media_url(eps[0], {})


def test_resolve_errors_on_failure(monkeypatch):
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _Session(_Resp(404)))
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(ProviderError):
        SwagitProvider().resolve_media_url(eps[0], {})


# --- keyless-/download fallback to page-scraped media (issue #120) -------------------------

KEYLESS = "https://granicus-aasmp-swagit-video.s3.amazonaws.com/dallastx/?X-Amz-Signature=abc"


def _segment(seq, name, title="Item"):
    return (
        f'{{"id":{seq},"seq":{seq},"title":"{title}","dfile":'
        f'"https://swagit-video.granicus.com/archive/2014/01/21/{name}.h264.mp4",'
        f'"file":"https://archive-stream.granicus.com/x/playlist.m3u8"}}'
    )


class _PageResp:
    def __init__(self, content):
        self.status_code = 200
        self.content = content
        self.text = content.decode()


class _RouteSession:
    """Routes /download to a keyless redirect and the video page to ``page``."""

    def __init__(self, page):
        self._page = page

    def get(self, url, timeout=None, allow_redirects=True):
        if url.endswith("/download"):
            return _Resp(302, KEYLESS)
        return _PageResp(self._page)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_parse_media_segments_ordered_by_seq():
    from citypods.providers.swagit import parse_media_segments

    page = b"<body>" + _segment(3, "617").encode() + _segment(2, "616").encode() + b"</body>"
    assert parse_media_segments(page) == [
        "https://swagit-video.granicus.com/archive/2014/01/21/616.h264.mp4",
        "https://swagit-video.granicus.com/archive/2014/01/21/617.h264.mp4",
    ]


def test_parse_segment_objects_returns_urls_and_titles():
    from citypods.providers.swagit import parse_segment_objects

    page = (
        b"<body>"
        + _segment(2, "616", title="Call to Order").encode()
        + _segment(3, "617", title="Item 1").encode()
        + b"</body>"
    )
    objs = parse_segment_objects(page)
    assert objs == [
        ("https://swagit-video.granicus.com/archive/2014/01/21/616.h264.mp4", "Call to Order"),
        ("https://swagit-video.granicus.com/archive/2014/01/21/617.h264.mp4", "Item 1"),
    ]


MIGRATED = "sanantonio_88c6c146-0fde-4f6e-b0ee-b22eed019f46.mp4"
DENTON = "denton-tx_3caa1df0-4554-41ca-9cf4-875717953eca.mp4"
HEX32 = "sanantonio_1757f658da02133f0f5e6ac78b31b44e.mp4"
BUCKET = "https://granicus-aasmp-swagit-video.s3.amazonaws.com"


@pytest.mark.parametrize(
    ("key", "status", "expected"),
    [
        # Migrated Granicus recording whose Swagit object does not exist: use Granicus's copy.
        (f"sanantoniotx/sanantonio/{MIGRATED}", 404, "archive"),
        (f"sanantoniotx/sanantonio/{MIGRATED}", 206, "bucket"),
        # A refusal says nothing about whether the object exists.
        (f"sanantoniotx/sanantonio/{MIGRATED}", 403, "bucket"),
        # The other two shapes: no site folder (Denton), and a 32-digit id.
        (f"denton-tx/{DENTON}", 404, "archive"),
        (f"sanantoniotx/sanantonio/{HEX32}", 404, "archive"),
        # Any other key stays as-is and is never probed.
        ("sanantoniotx/20171102.mp4", 404, "bucket"),
        (f"dallastx/dallas/{MIGRATED}", 404, "bucket"),
    ],
)
def test_resolve_missing_migrated_object_uses_granicus_archive(monkeypatch, key, status, expected):
    presigned = f"{BUCKET}/{key}?X-Amz=1"
    probes = []

    class _Object:
        status_code = status
        headers = {"Content-Length": "200000000"}

        def close(self):
            pass

    class _Keyed(_RouteSession):
        def get(self, url, timeout=None, allow_redirects=True, headers=None, stream=False):
            if url.endswith("/download"):
                return _Resp(302, presigned)
            # A presigned URL signs GET, so the probe must not be a HEAD.
            probes.append(url)
            return _Object()

    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _Keyed(b""))
    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", lambda *a, **kw: None)
    monkeypatch.setattr("citypods.http.make_session", lambda **_kw: _Keyed(b""))
    ep = parse_list(SAMPLE, ORIGIN)[0]
    url = SwagitProvider().resolve_media_url(ep, {"list_url": f"{ORIGIN}/x"})

    tenant, name = key.split("/")[-2:] if "/" in key else ("", key)
    archive = f"https://archive-video.granicus.com/{tenant}/{name}"
    assert url == (archive if expected == "archive" else presigned)
    migrated = name.startswith(f"{tenant}_")
    assert probes[:1] == ([presigned] if migrated else [])


@pytest.mark.parametrize(
    ("archive_status", "stream_status", "expected"),
    [
        (403, 200, "stream"),
        # A stream that cannot be told is tried, so it can never settle as removed.
        (403, 403, "stream"),
        (403, 404, "archive"),
        (200, 200, "archive"),
        # An archive that does not answer now may answer "gone" later; do not rest on it.
        (429, 403, "stream"),
        (429, 404, "archive"),
    ],
)
def test_resolve_falls_back_to_the_player_stream(
    monkeypatch, archive_status, stream_status, expected
):
    presigned = f"{BUCKET}/sanantoniotx/sanantonio/{MIGRATED}?X-Amz=1"

    class _Object:
        def __init__(self, status):
            self.status_code = status
            self.headers = {"Content-Length": "200000000"}

        def iter_content(self, chunk_size):
            return iter(
                [
                    b"<Error><Code>AccessDenied</Code></Error>"
                    if self.status_code == 403
                    else b"#EXTM3U"
                ]
            )

        def close(self):
            pass

    asked = []

    class _Keyed(_RouteSession):
        def get(self, url, timeout=None, allow_redirects=True, headers=None, stream=False):
            if url.endswith("/download"):
                return _Resp(302, presigned)
            asked.append(url)
            if url == presigned:
                return _Object(404)
            if url.startswith("https://archive-video.granicus.com/"):
                return _Object(archive_status)
            assert url.startswith("https://archive-stream.granicus.com/")
            return _Object(stream_status)

    monkeypatch.delenv("GRANICUS_PROXY_BASE_URL", raising=False)
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _Keyed(b""))
    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", lambda *a, **kw: None)
    monkeypatch.setattr("citypods.http.make_session", lambda **_kw: _Keyed(b""))
    ep = parse_list(SAMPLE, ORIGIN)[0]
    url = SwagitProvider().resolve_media_url(ep, {"list_url": f"{ORIGIN}/x"})
    first = len(asked)
    assert SwagitProvider().resolve_media_url(ep, {"list_url": f"{ORIGIN}/x"}) == url
    if archive_status != 429:  # a definite archive answer is not asked for again
        assert not [u for u in asked[first:] if u.startswith("https://archive-video.")]

    urls = {
        "archive": f"https://archive-video.granicus.com/sanantonio/{MIGRATED}",
        "stream": "https://archive-stream.granicus.com/OnDemand/_definst_/swagitVideo/"
        f"sanantonio/{MIGRATED}/playlist.m3u8",
    }
    assert url == urls[expected]


def test_migrated_archive_copy_can_be_relayed_by_the_worker():
    archive = f"https://archive-video.granicus.com/sanantonio/{MIGRATED}"
    proxied = GranicusWorkerFallback("https://proxy.example.com", "t").proxy_url(archive)

    assert proxied == f"https://proxy.example.com/v1/archive/sanantonio/{MIGRATED}"
    config = Path("workers/granicus-media-proxy/wrangler.jsonc").read_text()
    tenants = re.search(r'"ALLOWED_TENANTS":\s*"([^"]*)"', config).group(1).split(",")
    assert {"sanantonio", "denton-tx"} <= set(tenants)


def test_resolve_keyless_falls_back_to_single_segment(monkeypatch):
    page = b"<body>" + _segment(2, "616").encode() + b"</body>"
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RouteSession(page))
    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", lambda *a, **kw: None)
    eps = parse_list(SAMPLE, ORIGIN)
    url = SwagitProvider().resolve_media_url(eps[0], {"list_url": f"{ORIGIN}/x"})
    assert url == "https://swagit-video.granicus.com/archive/2014/01/21/616.h264.mp4"


def test_resolve_keyless_rejects_blocked_segment_url(monkeypatch):
    page = b"<body>" + _segment(2, "616").encode() + b"</body>"
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RouteSession(page))

    def _reject(*_a, **_kw):
        raise SecurityError("blocked")

    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", _reject)
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(SecurityError):
        SwagitProvider().resolve_media_url(eps[0], {"list_url": f"{ORIGIN}/x"})


def test_resolve_keyless_multi_segment_defers(monkeypatch):
    from citypods.providers.base import MEDIA_DEFERRED, MediaUnavailable

    page = b"<body>" + _segment(2, "616").encode() + _segment(3, "617").encode() + b"</body>"
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RouteSession(page))
    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", lambda *a, **kw: None)
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(MediaUnavailable, match="multi-segment") as exc:
        SwagitProvider().resolve_media_url(eps[0], {"list_url": f"{ORIGIN}/x"})
    assert exc.value.code == MEDIA_DEFERRED


def test_resolve_keyless_no_media_raises(monkeypatch):
    from citypods.providers.base import MEDIA_DEAD, MediaUnavailable

    monkeypatch.setattr(
        "citypods.providers.swagit.make_session", lambda: _RouteSession(b"<body>no media</body>")
    )
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(MediaUnavailable, match="no usable media") as exc:
        SwagitProvider().resolve_media_url(eps[0], {"list_url": f"{ORIGIN}/x"})
    assert exc.value.code == MEDIA_DEAD


def test_recorded_fixture_parses():
    eps = parse_list(fixture_bytes("swagit", "dallas-tx-city-council"), ORIGIN)
    assert eps
    assert all(e.media_kind == "hls" and e.video_url.endswith("/download") for e in eps)


VIDEO_PAGE = b"""<html><body>
<a class="playerControl" data-id="1" data-ts="51" data-end-ts="491"
   data-title="AGENDA\nCITY COUNCIL MEETING" href="/play/100/51">
   <span class="glyphicon"></span> AGENDA</a>
<a class="playerControl" data-id="2" data-ts="491" data-end-ts="2131"
   data-title="Open Microphone" href="/play/100/491">Open Microphone</a>
<a class="playerControl" data-id="3" data-ts="2131" data-title="Consent &amp; Agenda"
   href="/play/100/2131">Consent</a>
<a href="/videos/100/transcript">Download Transcript</a>
</body></html>"""


def test_parse_chapters_extracts_timestamps_and_titles():
    from citypods.providers.swagit import parse_chapters

    chapters = parse_chapters(VIDEO_PAGE)
    assert [c["start"] for c in chapters] == [51, 491, 2131]
    assert chapters[0] == {"start": 51, "end": 491, "title": "AGENDA CITY COUNCIL MEETING"}
    assert chapters[2]["title"] == "Consent & Agenda"  # entity unescaped
    assert chapters[2]["end"] is None  # no data-end-ts on the last item


def test_fetch_chapters_returns_chapters_and_transcript(monkeypatch):
    import citypods.providers.swagit as sw

    class FakeResp:
        status_code = 200
        content = VIDEO_PAGE
        text = VIDEO_PAGE.decode()

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, **kwargs):
            assert url == f"{ORIGIN}/videos/100"
            return FakeResp()

    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    ep = parse_list(SAMPLE, ORIGIN)[0]  # guid "100"
    chapters, transcript = SwagitProvider().fetch_chapters(ep, {"list_url": f"{ORIGIN}/x"})
    assert len(chapters) == 3
    assert transcript == f"{ORIGIN}/videos/100/transcript"


def test_fetch_chapters_no_transcript_link(monkeypatch):
    import citypods.providers.swagit as sw

    page = b'<a class="playerControl" data-ts="10" data-title="Item" href="/play/100/10">x</a>'

    class FakeResp:
        status_code = 200
        content = page
        text = page.decode()

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, **kwargs):
            return FakeResp()

    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    ep = parse_list(SAMPLE, ORIGIN)[0]
    chapters, transcript = SwagitProvider().fetch_chapters(ep, {"list_url": f"{ORIGIN}/x"})
    assert chapters and transcript is None


def test_probe_transcript_uses_conventional_endpoint(monkeypatch):
    import citypods.providers.swagit as sw

    class FakeResp:
        status_code = 200
        content = b"WEBVTT\n"

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, **kwargs):
            assert url == f"{ORIGIN}/videos/100/transcript"
            return FakeResp()

    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    monkeypatch.setattr(sw, "validate_source_url", lambda *a, **kw: None)
    ep = parse_list(SAMPLE, ORIGIN)[0]
    result = SwagitProvider().probe_transcript(ep, {})
    assert result == TranscriptProbe(
        url=f"{ORIGIN}/videos/100/transcript", status_code=200, content=b"WEBVTT\n"
    )


def test_fetch_chapters_rejects_redirect_response(monkeypatch):
    """get_with_worker_fallback disables auto-redirects, so a 3xx must be rejected, not parsed."""
    import citypods.providers.swagit as sw

    class FakeResp:
        status_code = 302
        content = b""
        text = ""

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, timeout=None, **kwargs):
            return FakeResp()

    monkeypatch.setattr(sw, "make_session", lambda: FakeSession())
    ep = parse_list(SAMPLE, ORIGIN)[0]
    with pytest.raises(ProviderError):
        SwagitProvider().fetch_chapters(ep, {"list_url": f"{ORIGIN}/x"})


# --- fetch_segment_objects (SwagitConcatPlanner entry point) ----------------------------------


def test_fetch_segment_objects_modern_meeting_returns_none(monkeypatch):
    """Keyed /download redirect → None (modern meeting, resolve_media_url handles it)."""
    presigned = "https://s3.amazonaws.com/dallastx/abc.mp4?X-Amz=1"
    monkeypatch.setattr(
        "citypods.providers.swagit.make_session", lambda: _Session(_Resp(302, presigned))
    )
    eps = parse_list(SAMPLE, ORIGIN)
    result = SwagitProvider().fetch_segment_objects(eps[0], {"list_url": f"{ORIGIN}/x"})
    assert result is None


def test_fetch_segment_objects_multi_segment_returns_pairs(monkeypatch):
    """Keyless redirect + multi-segment page → list of (url, title) pairs."""
    page = (
        b"<body>"
        + _segment(2, "616", title="Call to Order").encode()
        + _segment(3, "617", title="Item 1").encode()
        + b"</body>"
    )
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RouteSession(page))
    validated = []
    monkeypatch.setattr(
        "citypods.providers.swagit.validate_source_url",
        lambda url, **kw: validated.append((url, kw)),
    )
    eps = parse_list(SAMPLE, ORIGIN)
    result = SwagitProvider().fetch_segment_objects(eps[0], {"list_url": f"{ORIGIN}/x"})
    assert result == [
        ("https://swagit-video.granicus.com/archive/2014/01/21/616.h264.mp4", "Call to Order"),
        ("https://swagit-video.granicus.com/archive/2014/01/21/617.h264.mp4", "Item 1"),
    ]
    # Every scraped dfile URL is validated before any caller (SwagitConcatPlanner) can hand it
    # to ffmpeg — dfile URLs come from page HTML, not implicitly trusted.
    assert validated == [(url, {"resolve": True}) for url, _title in result]


def test_fetch_segment_objects_rejects_blocked_dfile_url(monkeypatch):
    page = (
        b"<body>"
        + _segment(2, "616", title="Call to Order").encode()
        + _segment(3, "617", title="Item 1").encode()
        + b"</body>"
    )
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RouteSession(page))

    def _reject(*_a, **_kw):
        raise SecurityError("blocked")

    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", _reject)
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(SecurityError):
        SwagitProvider().fetch_segment_objects(eps[0], {"list_url": f"{ORIGIN}/x"})


def test_fetch_segment_objects_rejects_video_page_redirect(monkeypatch):
    """A keyless /download redirect followed by a 3xx video page must be rejected, not parsed."""

    class _RedirectPageSession:
        def get(self, url, timeout=None, allow_redirects=True):
            if url.endswith("/download"):
                return _Resp(302, KEYLESS)
            return _Resp(302, f"{ORIGIN}/videos/100/")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RedirectPageSession())
    eps = parse_list(SAMPLE, ORIGIN)
    with pytest.raises(ProviderError):
        SwagitProvider().fetch_segment_objects(eps[0], {"list_url": f"{ORIGIN}/x"})


def test_fetch_segment_objects_single_segment(monkeypatch):
    """Single-segment keyless → list with one entry (caller checks length)."""
    page = b"<body>" + _segment(1, "616", title="Full Meeting").encode() + b"</body>"
    monkeypatch.setattr("citypods.providers.swagit.make_session", lambda: _RouteSession(page))
    monkeypatch.setattr("citypods.providers.swagit.validate_source_url", lambda *a, **kw: None)
    eps = parse_list(SAMPLE, ORIGIN)
    result = SwagitProvider().fetch_segment_objects(eps[0], {"list_url": f"{ORIGIN}/x"})
    assert len(result) == 1


# --- resolve_media_url fast-path for pre-planned concat episodes ------------------------------


def test_resolve_media_url_fast_path_when_sources_populated():
    """When ep.sources > 1 (set by SwagitConcatPlanner), resolve_media_url returns sources[0].ref
    without any network call."""
    from citypods.timeline import SourceMedia

    ep = parse_list(SAMPLE, ORIGIN)[0]
    ep.sources = [
        SourceMedia(
            id="s0",
            provider="swagit",
            ref="https://cdn.example.com/seg1.mp4",
            media_kind="direct",
            duration=1800.0,
            watch_url=None,
        ),
        SourceMedia(
            id="s1",
            provider="swagit",
            ref="https://cdn.example.com/seg2.mp4",
            media_kind="direct",
            duration=2700.0,
            watch_url=None,
        ),
    ]
    # No monkeypatching of make_session: any network call would raise → proves no call made.
    url = SwagitProvider().resolve_media_url(ep, {"list_url": f"{ORIGIN}/x"})
    assert url == "https://cdn.example.com/seg1.mp4"
