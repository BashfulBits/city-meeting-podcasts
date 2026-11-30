"""review/64 PR 1: Tier 0 resource-link building blocks. Offline, no network."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from citypods import resource_flag as F
from citypods import resource_links as R
from citypods.resource_links import (
    EpisodeContext,
    ResourceMention,
    Window,
    find_windows,
    ground_mention,
    process_mentions,
    resolve,
    tier0_candidates,
)
from citypods.security import SecurityError, validate_source_url

ROOT = Path(__file__).resolve().parent.parent


def segs(*texts: str, role: str | None = None) -> list[dict]:
    out = []
    for i, t in enumerate(texts):
        row = {"start": float(i * 10), "end": float(i * 10 + 9), "text": t}
        if role:
            row["speaker_role"] = role
        out.append(row)
    return out


def ctx(**kw) -> EpisodeContext:
    return EpisodeContext(**kw)


def test_flag_off_by_default():
    assert F.resource_links_enabled(None) is False
    assert F.resource_links_enabled({}) is False
    assert F.resource_links_enabled({"resource_links": {"enabled": "true"}}) is False
    cfg = yaml.safe_load((ROOT / "config" / "site_config.yml").read_text())
    assert cfg["resource_links"]["enabled"] is False
    assert F.resource_links_enabled(cfg) is False
    assert F.resource_links_rollout_families(cfg) == ["council"]


def test_url_field_rejected_by_schema():
    with pytest.raises(ValidationError):
        ResourceMention(
            title="x y", category="portal", quote="abc", window_id="w0", url="https://e.com"
        )
    assert "url" not in ResourceMention.model_fields


def test_hallucinated_quote_dropped_and_counted():
    window = Window("w0", tuple(segs("we discussed parking downtown")))
    m = ResourceMention(
        title="Local Government Code Section 211.006",
        category="statute_or_code",
        quote="Local Government Code Section 211.006",
        window_id="w0",
    )
    assert ground_mention(m, {"w0": window}) is None
    rows, dropped = process_mentions([m], {"w0": window}, ctx())
    assert rows == [] and dropped == 1


def test_unknown_window_dropped():
    m = ResourceMention(title="ab", category="other", quote="abc", window_id="nope")
    assert ground_mention(m, {}) is None


def test_identifier_not_in_quote_is_nulled():
    m = ResourceMention(
        title="ab",
        category="city_document",
        quote="the parking study",
        window_id="w",
        identifier="24-102",
    )
    assert R.sanitize_identifier(m) is None


def test_statute_resolves_and_grounds():
    s = segs(
        "so under Texas", "Local Government Code Section 211.006 the board", "must hold a hearing"
    )
    rows, dropped = tier0_candidates(s, ctx())
    adm = [r for r in rows if r.admitted]
    assert dropped == 0 and len(adm) == 1
    r = adm[0]
    assert r.label == "Texas Local Government Code § 211.006"
    assert (
        r.url
        if False
        else r.candidate_url == "https://statutes.capitol.texas.gov/Docs/LG/htm/LG.211.htm"
    )
    assert r.verify_needle == "211.006" and r.t_start == 10.0


def test_split_cite_across_segments_found():
    s = segs("filler", "under Local Government", "Code section 211.006 says", "more")
    rows, _ = tier0_candidates(s, ctx())
    assert any(r.admitted for r in rows)


def test_open_meetings_closed_session_denylisted():
    s = segs("pursuant to Government Code Section 551.071 we will retire")
    rows, _ = tier0_candidates(s, ctx())
    assert not any(r.admitted for r in rows)
    assert any(r.reject_reason == "unresolved" for r in rows)
    # a neighbouring Gov't Code section outside the denylist still resolves
    rows, _ = tier0_candidates(segs("Government Code Section 551.043 notice"), ctx())
    assert any(r.admitted for r in rows)


def test_resolution_matches_packet_only():
    atts = [
        {"name": "Resolution 24-102 Parking.pdf", "url": "https://docs.example.gov/a/24-102.pdf"}
    ]
    c = ctx(agenda_attachments=atts, provider_hosts=["docs.example.gov"])
    rows, _ = tier0_candidates(segs("we adopt Resolution No. 24-102 tonight"), c)
    r = [x for x in rows if x.admitted][0]
    assert (
        r.candidate_url == "https://docs.example.gov/a/24-102.pdf"
        and r.resolver == "numbered_instrument"
    )
    rows, _ = tier0_candidates(segs("we adopt Resolution 24-999 tonight"), c)
    assert not any(x.admitted for x in rows)


def test_ambiguous_packet_match_gives_no_link():
    atts = [
        {"name": "Resolution 24-102 A.pdf", "url": "https://docs.example.gov/a.pdf"},
        {"name": "Resolution 24-102 B.pdf", "url": "https://docs.example.gov/b.pdf"},
    ]
    c = ctx(agenda_attachments=atts, provider_hosts=["docs.example.gov"])
    rows, _ = tier0_candidates(segs("Resolution 24-102 passes"), c)
    assert not any(x.admitted for x in rows)


def test_agenda_packet_off_allowlist_or_http_rejected():
    for url in ("https://evil.example.net/x.pdf", "http://docs.example.gov/x.pdf"):
        atts = [{"name": "Resolution 24-102.pdf", "url": url}]
        c = ctx(agenda_attachments=atts, provider_hosts=["docs.example.gov"])
        rows, _ = tier0_candidates(segs("Resolution 24-102 passes"), c)
        assert not any(x.admitted for x in rows)
    # no provider hosts configured at all ⇒ nothing resolves
    c = ctx(agenda_attachments=[{"name": "Resolution 24-102.pdf", "url": "https://d.gov/x.pdf"}])
    assert not any(x.admitted for x in tier0_candidates(segs("Resolution 24-102"), c)[0])


def test_private_ip_and_http_urls_fail_static_gate():
    for url in ("https://127.0.0.1/x", "https://169.254.169.254/latest", "http://example.gov/x"):
        with pytest.raises(SecurityError):
            validate_source_url(url, allowed_hosts=[url.split("//")[1].split("/")[0]])
    # A literal private-IP provider URL is a static-gate pass (resolve=False does no DNS); PR 3's
    # verify() re-validates with resolve=True. Assert the gate itself rejects it at fetch time.
    with pytest.raises(SecurityError):
        validate_source_url("https://10.0.0.5/x.pdf", allowed_hosts=["10.0.0.5"], resolve=True)


def test_municipal_code_config_only():
    m = ResourceMention(
        title="Section 10-2 of the city code",
        category="statute_or_code",
        quote="Section 10-2 of the city code",
        window_id="w0",
        identifier="10-2",
    )
    assert resolve(m, ctx()) is None
    good = ctx(
        municipal_code={
            "host": "library.municode.com",
            "url_template": "https://library.municode.com/tx/x?nodeId={section}",
        }
    )
    assert resolve(m, good).url.endswith("nodeId=10-2")
    bad = ctx(
        municipal_code={
            "host": "library.municode.com",
            "url_template": "https://evil.example/{section}",
        }
    )
    assert resolve(m, bad) is None


def test_non_renderable_categories_never_resolve():
    s = segs("see the Austin American-Statesman article")
    m = ResourceMention(
        title="Statesman article",
        category="news_article",
        quote="Austin American-Statesman article",
        window_id="w0",
    )
    rows, _ = process_mentions([m], {"w0": Window("w0", tuple(s))}, ctx())
    assert rows[0].reject_reason == "category_not_rendered" and not rows[0].admitted


@pytest.mark.parametrize(
    "text",
    [
        "call me at 512-555-1234",
        "email bob@example.com",
        "follow @bobsmith",
        "I live at 123 Main Street",
        "see facebook.com/bob",
        "visit www.bob.com",
    ],
)
def test_privacy_screen(text):
    assert R.quote_fails_privacy_screen(text)
    assert not R.quote_fails_privacy_screen("Local Government Code Section 211.006")


def test_privacy_screen_rejects_mention_row():
    s = segs("Local Government Code Section 211.006 at 123 Main Street")
    m = ResourceMention(
        title="Local Government Code Section 211.006 at 123 Main Street",
        category="statute_or_code",
        quote="Local Government Code Section 211.006 at 123 Main Street",
        window_id="w0",
    )
    rows, _ = process_mentions([m], {"w0": Window("w0", tuple(s))}, ctx())
    assert rows[0].reject_reason == "privacy_screen"


def test_commenter_windows_fenced():
    s = segs("Local Government Code Section 211.006", role="commenter")
    assert find_windows(s) == []
    assert not any(r.admitted for r in tier0_candidates(s, ctx())[0])


def test_window_cap_and_dedup():
    texts = []
    for i in range(30):
        texts += ["filler"] * 8 + [f"Local Government Code Section {200 + i}.001 applies"]
    assert len(find_windows(segs(*texts))) <= R.MAX_WINDOWS
    rows, _ = tier0_candidates(
        segs("Tax Code Section 11.18 and again Tax Code Section 11.18"), ctx()
    )
    assert len([r for r in rows if r.admitted]) == 1


def test_no_cue_no_windows():
    assert find_windows(segs("hello", "parking is hard")) == []


def test_ai_rows_never_reach_official_link_render_path():
    """Structural: the official-link builders never read AI rows or this module (review/64 §1)."""
    import inspect

    from citypods import feeds

    for fn in (feeds.episode_resource_links, feeds.ordered_links):
        src = inspect.getsource(fn)
        assert "resource_links_verified" not in src and "resource_mention" not in src
    for name in ("models.py", "records.py"):
        text = (ROOT / "citypods" / name).read_text()
        assert "citypods.resource_links" not in text and "from .resource_links" not in text, name


def test_section_symbol_municipal_cite_found_and_ungrounded_identifier_not_used():
    assert find_windows(segs("see § 10-2 of the city code"))
    atts = [{"name": "Parking study 24-102.pdf", "url": "https://docs.example.gov/p.pdf"}]
    c = ctx(agenda_attachments=atts, provider_hosts=["docs.example.gov"])
    m = ResourceMention(
        title="Parking study 24-102",
        category="city_document",
        quote="the parking study",
        window_id="w0",
        identifier="24-102",
    )
    rows, _ = process_mentions([m], {"w0": Window("w0", tuple(segs("the parking study")))}, c)
    assert rows[0].identifier is None
    # The model-claimed identifier is not in the quote, so it must not steer resolution.
    assert rows[0].candidate_url == "https://docs.example.gov/p.pdf"
