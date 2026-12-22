"""One Granicus clip listed under several views is one meeting (not two records)."""

from citypods.providers import get_provider
from citypods.records import cross_view_duplicate_uids, visible_records

_BASE = "https://x.granicus.com"


def _rec(view: int, clip: int = 7, *, hosted: bool = True, body: str = "Zoning") -> dict:
    return {
        "provider_guid": f"{_BASE}/MediaPlayer.php?view_id={view}&clip_id={clip}",
        "body": body,
        "published": "2026-01-05T00:00:00+00:00",
        "audio": {"url": "https://a/x.m4a"} if hosted else {},
    }


def test_lowest_view_stands_for_the_meeting():
    records = {"a": _rec(12), "b": _rec(10), "c": _rec(9, clip=8)}

    assert cross_view_duplicate_uids(records) == {"a"}
    assert set(visible_records(records)) == {"b", "c"}
    assert set(records) == {"a", "b", "c"}  # nothing is removed from the store


def test_hosted_copy_is_preferred_over_a_lower_view():
    assert cross_view_duplicate_uids({"a": _rec(9, hosted=False), "b": _rec(12)}) == {"a"}


def test_different_bodies_dates_or_hosts_are_not_merged():
    other_host = _rec(9)
    other_host["provider_guid"] = "https://y.granicus.com/MediaPlayer.php?view_id=9&clip_id=7"
    later = {**_rec(9), "published": "2026-02-05T00:00:00+00:00"}
    records = {"a": _rec(10), "b": _rec(9, body="City Council"), "c": other_host, "d": later}

    assert cross_view_duplicate_uids(records) == frozenset()


def _page(view: int, extra: str = "") -> bytes:
    player = f"//x.granicus.com/MediaPlayer.php?view_id={view}&clip_id=7"
    return f"""<table><tr>
<td class="listItem" headers="Name">Zoning</td>
<td class="listItem" headers="Date">Jan 5, 2026</td>
<td class="listItem"><a onclick="window.open('{player}','player')">Video</a>{extra}</td>
</tr></table>""".encode()


def test_fetch_lists_a_clip_once_and_keeps_every_views_links(monkeypatch):
    pages = {
        "5": _page(5),
        "9": _page(9, f'<a href="{_BASE}/MinutesViewer.php?view_id=9&clip_id=7">Minutes</a>'),
    }

    class Response:
        status_code = 200

        def __init__(self, url):
            self.content = pages[url.rsplit("=", 1)[1]]

    monkeypatch.setattr(
        "citypods.providers.granicus.provider_get", lambda _s, url, **_k: Response(url)
    )
    source = {
        "feed_urls": [f"{_BASE}/ViewPublisherRSS.php?view_id={v}" for v in (5, 9)],
    }

    [episode] = get_provider("granicus").fetch_episodes(source)

    assert episode.guid.endswith("view_id=5&clip_id=7")
    assert episode.links["minutes"].endswith("view_id=9&clip_id=7")


def test_copy_with_the_transcript_stands_for_the_meeting():
    richer = {**_rec(12), "transcript": {"key": "t"}}
    assert cross_view_duplicate_uids({"a": _rec(9), "b": richer}) == {"a"}
