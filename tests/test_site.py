"""Tests for index rendering (JSON-backed virtualization + no-JS fallback)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from citypods.models import City
from citypods.site import render_city_request_page, render_index, render_search_page


def _city(slug, author, title):
    return City(
        slug=slug,
        provider="granicus",
        source={"feed_url": "u"},
        podcast_title=title,
        podcast_author=author,
        podcast_email="",
        podcast_description="d",
        state="TX",
    )


def _render(cities):
    return render_index(
        cities,
        {"site_title": "T", "site_description": "D"},
        "https://e.test",
        {c.slug: {"has_audio": True, "has_video": False} for c in cities},
    )


def _dataset(html):
    m = re.search(r'<script id="data" type="application/json">(.*?)</script>', html, re.S)
    assert m, "embedded dataset not found"
    return json.loads(m.group(1))


def test_index_embeds_json_dataset_grouped_by_author():
    cities = [
        _city("a-tx-council", "City of A, TX", "A — Council"),
        _city("a-tx-zoning", "City of A, TX", "A — Zoning"),
        _city("b-tx-council", "City of B, TX", "B — Council"),
    ]
    data = _dataset(_render(cities))
    # Two author groups; the A group carries both feeds.
    labels = {g["label"]: len(g["feeds"]) for g in data}
    assert labels == {"City of A, TX": 2, "City of B, TX": 1}
    # Builder-only key is stripped; search strings are lowercased.
    for g in data:
        assert "search_parts" not in g
        assert g["search"] == g["search"].lower()
        for f in g["feeds"]:
            assert {"url", "label", "has_audio", "has_video", "search"} <= set(f)


def test_index_has_noscript_fallback_listing_all_feeds():
    html = _render([_city("a-tx-council", "City of A, TX", "A — Council")])
    noscript = html[html.index("<noscript>") : html.index("</noscript>")]
    assert "City of A, TX" in noscript
    assert "https://e.test/a-tx-council/" in noscript


def test_search_page_points_at_static_manifest_and_vendored_engine():
    html = render_search_page({"site_title": "T", "site_description": "D"}, "https://e.test")
    assert 'const manifestUrl = "/data/search/manifest.json";' in html
    assert 'src="/assets/minisearch-7.1.2.js"' in html
    assert "Search meetings" in html
    assert 'id="tag"' in html
    assert 'id="coverage"' in html
    assert 'id="source"' not in html
    assert "Transcript coverage:" in html
    assert "documentKey(shard.source_key, doc.uid)" in html
    # Withheld results deliberately set their timestamp to null before an href is assembled.
    assert "const time = doc.is_withheld ? null : hitTime(doc, terms);" in html
    assert "unavailable" in html
    assert "Transcript coverage temporarily unavailable." in html
    assert "window.setTimeout(search, 200)" in html


def test_city_request_page_wires_public_formspark_and_turnstile_values():
    html = render_city_request_page(
        {
            "site_title": "T",
            "site_description": "D",
            "city_request_form": {
                "formspark_action": "https://submit-form.com/public-form-id",
                "turnstile_site_key": "public-site-key",
            },
        },
        "https://e.test",
    )
    assert 'action="https://submit-form.com/public-form-id"' in html
    assert 'data-sitekey="public-site-key"' in html
    assert 'name="city_state"' in html
    assert 'name="email"' in html
    assert 'name="cf-turnstile-response"' not in html
    assert "new FormData(form)" in html


def test_index_hides_global_search_link_when_disabled():
    city = _city("a-tx-council", "City of A, TX", "A — Council")
    html = render_index(
        [city],
        {"site_title": "T", "site_description": "D"},
        "https://e.test",
        search_enabled=False,
    )
    assert "/search/" not in html


def test_city_page_keeps_video_only_episode_for_video_only_city(monkeypatch):
    # CR2-CP-12: filtering episodes on the audio enclosure only meant a video-only city
    # (has_audio=False, has_video=True) rendered zero episodes despite a populated video feed.
    from datetime import UTC, datetime

    import citypods.site as site_mod
    from citypods.models import Episode

    def fake_enclosure_url(ep, kind):
        return "https://cdn/x.mp4" if kind == "video" else None

    monkeypatch.setattr(site_mod, "enclosure_url", fake_enclosure_url)

    ep = Episode(
        guid="g",
        title="City Council – May 1",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://cdn/x.mp4",
        media_kind="direct",
    )
    html = site_mod.render_city_page(
        _city("x-tx", "City of X", "X — Council"),
        "https://e.test",
        [ep],
        has_audio=False,
        has_video=True,
    )
    assert "City Council – May 1" in html


def test_city_page_drops_episode_with_no_enclosure_for_either_offered_kind(monkeypatch):
    from datetime import UTC, datetime

    import citypods.site as site_mod
    from citypods.models import Episode

    monkeypatch.setattr(site_mod, "enclosure_url", lambda ep, kind: None)

    ep = Episode(
        guid="g",
        title="Should Not Appear",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://cdn/x.mp4",
        media_kind="direct",
    )
    html = site_mod.render_city_page(
        _city("x-tx", "City of X", "X — Council"),
        "https://e.test",
        [ep],
        has_audio=True,
        has_video=True,
    )
    assert "Should Not Appear" not in html


def test_render_redirect_page_escapes_the_url():
    from citypods.site import render_redirect_page

    html = render_redirect_page('https://x.test/"><script>alert(1)</script>')
    assert "<script>" not in html
    assert "&lt;script&gt;" in html


def test_city_page_renders_episode_resource_links():
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.site import render_city_page

    ep = Episode(
        guid="g",
        title="City Council – May 1",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://cdn/x.mp4",
        media_kind="direct",
        links={"canonical_video": "https://watch/page", "agenda": "https://agenda.pdf"},
    )
    html = render_city_page(_city("x-tx", "City of X", "X — Council"), "https://e.test", [ep])
    # agenda label appears before the video link (LINK_LABELS order) and both are linked
    assert '<a href="https://agenda.pdf">Agenda</a>' in html
    assert '<a href="https://watch/page">Watch the video</a>' in html
    assert html.index("Agenda</a>") < html.index("Watch the video</a>")


def test_archive_renders_calendar_only_rows_without_making_them_episode_pages():
    from datetime import UTC, datetime

    from citypods.models import AgendaRecord, Episode
    from citypods.site import render_city_archive_page

    episode = Episode(
        guid="archive-1",
        uid="episode-1",
        title="Recorded Council Meeting",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://cdn.example/recording.mp4",
        body="City Council",
    )
    html = render_city_archive_page(
        _city("x-tx", "City of X", "X — Council"),
        "https://e.test",
        [episode],
        calendar_records=[
            AgendaRecord(
                body="City Council",
                title="Duplicate Calendar Row",
                published=episode.published,
                video_guid="archive-1",
            ),
            AgendaRecord(
                body="Library Board",
                title="Library Board Meeting",
                published=datetime(2026, 5, 2, tzinfo=UTC),
                links={"agenda": "https://agenda.example/library.pdf"},
                uid="calendar-only",
            ),
        ],
    )

    assert "Recorded Council Meeting" in html
    assert "Duplicate Calendar Row" not in html
    assert "Calendar-only meetings" in html
    assert "Library Board Meeting" in html
    assert '<a href="https://agenda.example/library.pdf">Agenda</a>' in html
    assert "/calendar-only/" not in html


def test_city_page_renders_original_provider_transcript_link():
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.site import render_city_page

    ep = Episode(
        guid="g",
        title="City Council - May 1",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://cdn/x.mp4",
        media_kind="direct",
        links={"agenda": "https://agenda.pdf"},
        provider_transcript={
            "known_good": {
                "hosted_url": "https://cdn/provider/original.vtt",
                "format": "vtt",
                "synced": True,
            }
        },
    )
    html = render_city_page(_city("x-tx", "City of X", "X - Council"), "https://e.test", [ep])

    assert '<a href="https://agenda.pdf">Agenda</a>' in html
    assert (
        '<a href="https://cdn/provider/original.vtt">Original city-provided transcript</a>' in html
    )


def test_city_page_formats_float_duration_from_archival_metadata():
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.site import render_city_page

    ep = Episode(
        guid="g",
        title="City Council",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://cdn/x.mp4",
        media_kind="direct",
        duration=3660.5,
    )

    html = render_city_page(_city("x-tx", "City of X", "X — Council"), "https://e.test", [ep])

    assert "1h 01m" in html


def test_meeting_page_renders_permalinks_chapters_and_transcript(sample_city):
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.site import render_meeting_page

    ep = Episode(
        guid="g",
        uid="meeting-1",
        title="City Council - May 1",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://media.example/x.mp4",
        hosted_audio_url="https://cdn.example/x.m4a",
        transcript_hosted_url="https://cdn.example/x.vtt",
        transcript_format="vtt",
        transcript_synced=True,
        duration=600,
        links={"canonical_video": "https://city.granicus.com/MediaPlayer.php?view_id=1&clip_id=2"},
        chapters=[{"start": 120, "title": "Public comment"}],
        chapters_basis="served",
    )
    html = render_meeting_page(
        sample_city,
        ep,
        "https://e.test",
        site_config={"github_repo": "owner/repo"},
    )
    assert 'rel="canonical" href="https://e.test/denton-tx/meeting-1/"' in html
    assert 'src="https://cdn.example/x.m4a"' in html
    assert "Public comment" in html
    assert "Loading transcript" in html
    assert "Report a problem" in html
    assert "starttime=120" in html


def test_meeting_page_renders_escaped_publication_note_separately(sample_city):
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.site import render_meeting_page

    ep = Episode(
        guid="g",
        uid="meeting-note",
        title="Official title",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://media.example/x.mp4",
        description="Official description.",
        publication_note="Board & Council <proceedings>.",
    )
    html = render_meeting_page(sample_city, ep, "https://e.test")
    assert "Board &amp; Council &lt;proceedings&gt;." in html
    assert "Official description." in html


def test_meeting_page_shows_the_reason_for_an_admitted_quote(sample_city):
    from datetime import UTC, datetime

    from citypods.models import Episode
    from citypods.records import meeting_page_hash
    from citypods.site import render_meeting_page

    ep = Episode(
        guid="g",
        uid="why-1",
        title="Council meeting",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://media.example/x.mp4",
    )
    ep.moment_pullquote_candidates = [
        {"admission": "admitted", "quote": "A quote.", "start": 1, "end": 9}
    ]
    without_reason = meeting_page_hash(ep)
    ep.moment_pullquote_candidates[0]["why"] = "Fees <double>."
    html = render_meeting_page(sample_city, ep, "https://e.test")
    assert "Fees &lt;double&gt;." in html
    assert "AI-written context" in html
    assert meeting_page_hash(ep) != without_reason


def test_stored_quote_reasons_invalidate_pages_and_feeds_once(monkeypatch):
    """An archived quote that already had a reason must re-render without any data change."""
    from datetime import UTC, datetime

    from citypods import records
    from citypods.models import Episode

    ep = Episode(
        guid="g",
        uid="why-2",
        title="Council meeting",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://media.example/x.mp4",
    )
    ep.moment_pullquote_candidates = [{"admission": "admitted", "quote": "Q.", "why": "Because."}]
    page = records.meeting_page_hash(ep)
    feed = records.feed_content_hash([ep], "fp")
    monkeypatch.setattr(records, "_shows_moment_reason", lambda _: False)
    assert records.meeting_page_hash(ep) != page
    assert records.feed_content_hash([ep], "fp") != feed


def test_meeting_page_keeps_unavailable_recording_discoverable(sample_city):
    from datetime import UTC, datetime

    from citypods.availability import CONFIRMED_EMPTY, MediaAvailability
    from citypods.models import Episode
    from citypods.site import render_meeting_page

    ep = Episode(
        guid="g",
        uid="missing-1",
        title="Missing meeting",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://media.example/x.mp4",
        media_availability=MediaAvailability(state=CONFIRMED_EMPTY, reason="empty file"),
    )
    html = render_meeting_page(sample_city, ep, "https://e.test")
    assert "Recording unavailable" in html
    assert "empty file" in html
    assert '<audio id="player"' not in html


def test_city_page_links_recent_meetings_and_archive(sample_city, sample_episodes):
    from citypods.site import render_city_page

    sample_episodes[0].uid = "meeting-1"
    html = render_city_page(sample_city, "https://e.test", [sample_episodes[0]])
    assert 'href="https://e.test/denton-tx/meeting-1/"' in html
    assert 'href="https://e.test/denton-tx/archive/"' in html


def test_city_archive_lists_retained_unavailable_meetings(sample_city):
    from datetime import UTC, datetime

    from citypods.availability import CONFIRMED_EMPTY, MediaAvailability
    from citypods.models import Episode
    from citypods.site import render_city_archive_page

    ep = Episode(
        guid="g",
        uid="missing-1",
        title="Missing meeting",
        published=datetime(2026, 5, 1, tzinfo=UTC),
        video_url="https://media.example/x.mp4",
        media_availability=MediaAvailability(state=CONFIRMED_EMPTY, reason="empty file"),
    )
    html = render_city_archive_page(sample_city, "https://e.test", [ep])
    assert 'href="https://e.test/denton-tx/missing-1/"' in html
    assert "Confirmed Empty" in html


def test_search_http_base_uses_same_origin_assets_and_preserves_subpath():
    html = render_search_page({"site_title": "T"}, "http://e.test/project/")
    assert 'const manifestUrl = "/project/data/search/manifest.json";' in html
    assert 'src="/project/assets/minisearch-7.1.2.js"' in html
    assert "fetch(searchAssetUrl(shard.shard_url))" in html


def test_search_legacy_shard_url_upgrade_in_javascript():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node unavailable for JavaScript URL regression")
    html = render_search_page({"site_title": "T"}, "http://e.test")
    helper = html.split("function searchAssetUrl(value) {", 1)[1].split(
        "async function loadShard", 1
    )[0]
    script = "function searchAssetUrl(value) {" + helper
    script += """
    const window = {location: new URL('https://e.test/search/')};
    const secure = [searchAssetUrl('http://e.test/data/search/old.json'),
      searchAssetUrl('http://other.test/data/search/other.json')];
    window.location = new URL('http://localhost:8000/search/');
    console.log(JSON.stringify([...secure,
      searchAssetUrl('http://localhost:8000/data/search/dev.json')]));
    """
    result = subprocess.run([node, "-e", script], check=True, capture_output=True, text=True)
    assert json.loads(result.stdout) == [
        "https://e.test/data/search/old.json",
        "http://other.test/data/search/other.json",
        "http://localhost:8000/data/search/dev.json",
    ]


def test_resolve_base_url_enforces_https_for_production_custom_domain(monkeypatch):
    from citypods.run import _resolve_base_url

    site_config = {"custom_domain": "www.citymeetings.fyi"}

    # Production custom domain passed explicitly over HTTP is upgraded to HTTPS
    assert (
        _resolve_base_url("http://www.citymeetings.fyi", site_config)
        == "https://www.citymeetings.fyi"
    )
    assert (
        _resolve_base_url("http://www.citymeetings.fyi/", site_config)
        == "https://www.citymeetings.fyi/"
    )

    # Localhost and 127.0.0.1 development remain HTTP
    assert _resolve_base_url("http://localhost:8000", site_config) == "http://localhost:8000"
    assert (
        _resolve_base_url("http://127.0.0.1:8000/subpath", site_config)
        == "http://127.0.0.1:8000/subpath"
    )

    # PAGES_BASE_URL environment variable targeting production domain is upgraded to HTTPS
    monkeypatch.setenv("PAGES_BASE_URL", "http://www.citymeetings.fyi/")
    assert _resolve_base_url(None, site_config) == "https://www.citymeetings.fyi/"

    # Without PAGES_BASE_URL or explicit base_url, defaults to custom_domain over HTTPS
    monkeypatch.delenv("PAGES_BASE_URL", raising=False)
    assert _resolve_base_url(None, site_config) == "https://www.citymeetings.fyi"

    # Without custom_domain, defaults to http://localhost:8000
    assert _resolve_base_url(None, {}) == "http://localhost:8000"


def test_clean_feed_label_strips_selector_syntax_and_city_prefixes():
    from citypods.site import _feed_label

    city1 = City(
        slug="denton-tx-civil-service",
        provider="granicus",
        source={"body": "Civil Service Commission on *"},
        podcast_title="Denton: Civil Service Commission",
        podcast_author="City of Denton, TX",
        podcast_email="",
        podcast_description="",
        state="TX",
    )
    assert _feed_label(city1) == "Civil Service Commission"

    city2 = City(
        slug="addison-tx-city-council",
        provider="granicus",
        source={},
        podcast_title="Addison: City Council",
        podcast_author="Town of Addison, TX",
        podcast_email="",
        podcast_description="",
        state="TX",
    )
    assert _feed_label(city2) == "City Council"

    city3 = City(
        slug="dallas-tx-tif",
        provider="granicus",
        source={"body": "TIF *"},
        podcast_title="Dallas: TIF Meetings",
        podcast_author="City of Dallas, TX",
        podcast_email="",
        podcast_description="",
        state="TX",
    )
    assert _feed_label(city3) == "TIF"
