"""review/64 PR 5: rendering of AI-extracted resource rows. Offline."""

from __future__ import annotations

from datetime import UTC, datetime

from citypods import feeds
from citypods.models import Episode
from citypods.records import feed_content_hash, meeting_page_hash

ROW = {
    "label": "Texas Tax Code § 11.18",
    "url": "https://statutes.capitol.texas.gov/Docs/TX/htm/TX.11.htm",
    "category": "statute_or_code",
    "resolver": "tx_statute",
    "t_start": 3725.0,
    "status": "ok",
}


def ep(**kw) -> Episode:
    values = dict(
        guid="g", uid="u1", title="Council", published=datetime(2026, 11, 1, tzinfo=UTC),
        video_url="https://v.example/m.mp4",
    )  # fmt: skip
    values.update(kw)
    return Episode(**values)


def test_empty_is_byte_identical_flag_on_or_off():
    plain = ep(summary="S", links={"agenda": "https://a.example/x"})
    base = feeds.episode_notes_html(plain)
    assert feeds.episode_notes_html(plain, resource_links=True) == base
    assert feeds.episode_resource_mentions_html(plain) == ""
    assert feeds.episode_notes_html(ep(), resource_links=True) == ""


def test_flag_off_with_rows_is_byte_identical():
    with_rows = ep(
        summary="S", links={"agenda": "https://a.example/x"}, resource_links_verified=[ROW]
    )
    plain = ep(summary="S", links={"agenda": "https://a.example/x"})
    assert feeds.episode_notes_html(with_rows) == feeds.episode_notes_html(plain)


def test_official_links_byte_identical_with_ai_rows():
    base = ep(links={"agenda": "https://a.example/x"})
    rows = ep(links={"agenda": "https://a.example/x"}, resource_links_verified=[ROW])
    assert feeds.episode_resource_links(base) == feeds.episode_resource_links(rows)
    on = feeds.episode_notes_html(rows, resource_links=True)
    official = feeds.episode_notes_html(base, resource_links=True)
    assert on.startswith(official.replace("]]>", "]]&gt;"))  # official part is a verbatim prefix
    assert "Referenced in this meeting (AI-extracted; links checked automatically)" in on
    assert rows.links == {"agenda": "https://a.example/x"}  # never mixed into ep.links


def test_feed_with_only_ai_rows_still_renders():
    html = feeds.episode_notes_html(ep(resource_links_verified=[ROW]), resource_links=True)
    assert 'rel="nofollow noopener"' in html and "mentioned at 1:02:05" in html
    assert "Texas Tax Code § 11.18" in html and "<p>Resources:</p>" not in html


def test_dead_bad_and_http_rows_are_hidden_and_cap_applies():
    bad = [
        {**ROW, "status": "dead"},
        {**ROW, "url": "http://insecure.example/x"},
        {**ROW, "label": "  "},
        "junk",
        {**ROW, "status": "recheck", "label": "Recheck row"},
    ]
    rows = feeds.episode_resource_mention_rows(ep(resource_links_verified=bad))
    assert [r["label"] for r in rows] == ["Recheck row"]
    many = [{**ROW, "label": f"L{i}", "t_start": float(100 - i)} for i in range(12)]
    out = feeds.episode_resource_mention_rows(ep(resource_links_verified=many))
    assert len(out) == 8 and out[0]["t"] <= out[-1]["t"]


def test_escaping_and_cdata_terminator():
    row = {**ROW, "label": "A <b>& ]]> B", "url": "https://x.example/?a=1&b=2"}
    html = feeds.episode_notes_html(ep(resource_links_verified=[row]), resource_links=True)
    assert "<b>" not in html and "]]>" not in html and "&amp;b=2" in html


def test_hashes_unchanged_when_off_or_empty_and_change_when_on():
    plain, rows = ep(), ep(resource_links_verified=[ROW])
    assert feed_content_hash([plain], "f") == feed_content_hash([rows], "f")
    assert feed_content_hash([plain], "f", include_resource_links=True) == feed_content_hash(
        [plain], "f"
    )
    assert feed_content_hash([rows], "f", include_resource_links=True) != feed_content_hash(
        [rows], "f"
    )
    assert meeting_page_hash(plain) == meeting_page_hash(rows)
    assert meeting_page_hash(rows, include_resource_links=True) != meeting_page_hash(rows)


def test_permalink_block_only_when_flag_on():
    from citypods.site import render_meeting_page
    from tests.test_stages import _city

    city, e = _city(), ep(resource_links_verified=[ROW])
    off = render_meeting_page(city, e, "https://site.example", site_config={})
    on = render_meeting_page(
        city, e, "https://site.example", site_config={"resource_links": {"enabled": True}}
    )
    assert "Referenced in this meeting" not in off
    assert "Referenced in this meeting" in on and "#t=3725" in on
    # the existing .chapter-seek handler seeks the already-loaded player on click
    assert 'class="chapter-seek" data-seconds="3725"' in on
    assert "Official links" not in on or "Texas Tax Code" not in on.split("Referenced")[0]
    plain = render_meeting_page(city, ep(), "https://site.example", site_config={})
    assert off == plain  # flag off ⇒ page byte-identical to a page without rows
