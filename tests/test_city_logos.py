"""Tests for reviewed city-logo discovery, refresh, approval, and overrides."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote_plus, urlencode

import pytest
import yaml
from PIL import Image, ImageDraw

from citypods import city_logos
from citypods.artwork import seal_path
from citypods.city_logos import (
    FetchResponse,
    GuardedFetcher,
    LogoStore,
    LogoSubject,
    decode_image,
    discover_logo,
    discover_logo_cdn,
    discover_seal_search,
    discover_site_crawl,
    discover_site_metadata,
    resolve_logo_path,
    run_refresh,
)
from citypods.models import City
from citypods.security import SecurityError

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


class FakeFetcher:
    def __init__(self, responses: dict[str, bytes | tuple[int, bytes]]):
        self.responses = responses
        self.calls: list[str] = []

    def get(self, url: str, *, max_bytes: int = 20_000_000) -> FetchResponse:
        self.calls.append(url)
        value = self.responses.get(url)
        if value is None:
            return FetchResponse(url=url, status=404, body=b"", final_url=url)
        if isinstance(value, tuple):
            status, body = value
        else:
            status, body = 200, value
        return FetchResponse(url=url, status=status, body=body, final_url=url)


def logo_png(size: int = 800, variant: str = "a", fmt: str = "PNG") -> bytes:
    img = Image.new("RGB", (size, size), "white")
    d = ImageDraw.Draw(img)
    s = size
    w = max(2, s // 40)
    if variant == "a":
        d.rectangle([s * 0.05, s * 0.05, s * 0.95, s * 0.95], outline="black", width=w)
        d.polygon([(s * 0.18, s * 0.82), (s * 0.5, s * 0.12), (s * 0.82, s * 0.82)], fill="#1f4e9c")
        d.ellipse([s * 0.36, s * 0.48, s * 0.64, s * 0.78], fill="#d4a017")
    else:
        d.rectangle([s * 0.05, s * 0.05, s * 0.95, s * 0.95], fill="#333333")
        d.ellipse([s * 0.1, s * 0.1, s * 0.5, s * 0.5], fill="#c33f3d")
        d.rectangle([s * 0.55, s * 0.55, s * 0.9, s * 0.9], fill="#a1cbc9")
    buf = io.BytesIO()
    img.save(buf, fmt)
    return buf.getvalue()


def subject(**overrides) -> LogoSubject:
    base = dict(
        entity="dallas-tx",
        key="city-of-dallas-tx",
        name="Dallas",
        state="TX",
        website="https://city.example.gov",
    )
    base.update(overrides)
    return LogoSubject(**base)


def dallas_city() -> City:
    return City(
        slug="dallas-tx-city-council",
        provider="legistar",
        source={"calendar_url": "https://cityofdallas.legistar.com/Calendar.aspx"},
        podcast_title="Dallas: City Council",
        podcast_author="City of Dallas, TX",
        podcast_email="",
        podcast_description="d",
        city_entity="dallas-tx",
        state="TX",
        city_website="https://city.example.gov",
    )


def _seed_approved(store: LogoStore, subj: LogoSubject, img: bytes, url: str) -> dict:
    cand = decode_image(img, source_url=url, method="site_crawl")
    assert cand is not None
    store.save_proposal(subj, cand, reason="no_approved_logo", now=NOW)
    return store.approve(subj.entity, approved_by="tester", now=NOW)


# ---------------------------------------------------------------------------
# Fallback chain
# ---------------------------------------------------------------------------


def test_site_crawl_prefers_header_logo():
    home = (
        b"<html><body><header><a href='/'><img class='header-site-logo' "
        b"src='/logo.png' alt='City of Dallas logo'></a></header></body></html>"
    )
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            "https://city.example.gov/logo.png": logo_png(800, "a"),
        }
    )
    res = discover_logo(subject(), fetcher)
    assert res.method == "site_crawl"
    assert res.chosen is not None
    assert res.chosen.source_url == "https://city.example.gov/logo.png"
    assert res.chosen.width == 800
    assert res.chosen.is_small is False
    assert res.similar == {}


def test_fallback_to_site_metadata_then_logo_cdn():
    # A plain favicon URL has no logo signal in site_crawl, so metadata wins the fallback.
    home = b"<html><head><link rel='icon' href='/favicon.png'></head><body></body></html>"
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            "https://city.example.gov/favicon.png": logo_png(64, "a"),
        }
    )
    meta = discover_site_metadata(subject(), fetcher)
    assert meta.candidate is not None
    assert meta.candidate.source_url == "https://city.example.gov/favicon.png"
    res = discover_logo(subject(), fetcher)
    assert res.method == "site_metadata"
    assert res.chosen is not None and res.chosen.width == 64
    assert res.similar.get("attempted") is True

    # Blocked/unreachable homepage falls through to the domain logo CDN.
    brandfetch = json.dumps(
        [
            {
                "domain": "city.example.gov",
                "icon": "https://cdn.brandfetch.io/abc/w/128/h/128/icon.webp",
            }
        ]
    ).encode()
    cdn = FakeFetcher(
        {
            "https://city.example.gov": (403, b"blocked"),
            "https://api.brandfetch.io/v2/search/city.example.gov": brandfetch,
            "https://cdn.brandfetch.io/abc/w/512/h/512/icon.webp": logo_png(512, "a"),
        }
    )
    cdn_res = discover_logo_cdn(subject(website="https://www.city.example.gov"), cdn)
    assert cdn_res.candidate is not None
    assert "w/512/h/512" in cdn_res.candidate.source_url
    full = discover_logo(subject(website="https://www.city.example.gov"), cdn)
    assert full.method == "logo_cdn"
    assert full.chosen is not None and full.chosen.width == 512


def test_site_crawl_skips_unreachable_home():
    fetcher = FakeFetcher({"https://city.example.gov": (503, b"down")})
    res = discover_site_crawl(subject(), fetcher)
    assert res.candidate is None
    assert res.attempts[0]["status"] == "home_unreachable"


# ---------------------------------------------------------------------------
# Similar-image search for small logos
# ---------------------------------------------------------------------------


def test_small_logo_triggers_similar_url_variant_search():
    home = (
        b"<html><body><header><a href='/'><img class='header-site-logo' "
        b"src='/logo-120x120.png' alt='City logo'></a></header></body></html>"
    )
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            "https://city.example.gov/logo-120x120.png": logo_png(120, "a"),
            "https://city.example.gov/logo.png": logo_png(800, "a"),
        }
    )
    res = discover_logo(subject(), fetcher)
    assert res.chosen is not None
    assert res.chosen.source_url == "https://city.example.gov/logo.png"
    assert res.chosen.width == 800
    assert res.similar["upgraded"] is True
    assert res.similar["origin"] == "url_variant"
    assert res.similar["seed"]["width"] == 120


def test_size_variant_urls_strip_resize_query_controls():
    base = "https://content.civicplus.com/api/assets/abc"
    assert city_logos._size_variant_urls(base + "?width=180&height=180&mode=crop") == [base]
    assert city_logos._size_variant_urls(base + "?width=180&cache=1800") == [base + "?cache=1800"]
    assert city_logos._size_variant_urls(base + "?cache=1800") == []


def test_small_metadata_logo_upgrades_by_stripping_resize_query():
    resized = "https://content.example.gov/api/assets/abc?width=180&height=180&mode=crop"
    original = "https://content.example.gov/api/assets/abc"
    home = (
        b"<html><head><link rel='apple-touch-icon' href='" + resized.encode() + b"'></head></html>"
    )
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            resized: logo_png(180, "a"),
            original: logo_png(260, "a"),
        }
    )
    res = discover_logo(subject(), fetcher)
    assert res.method == "site_metadata"
    assert res.chosen is not None
    assert res.chosen.source_url == original
    assert res.chosen.width == 260
    assert res.similar["origin"] == "url_variant"
    assert res.similar["upgraded"] is True


def test_large_logo_checks_resize_variant_without_web_search():
    resized = "https://content.example.gov/api/assets/abc?width=512&height=512&mode=crop"
    original = "https://content.example.gov/api/assets/abc"
    home = b"<html><body><img class='header-site-logo' src='" + resized.encode()
    home += b"' alt='City logo'></body></html>"
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            resized: logo_png(512, "a"),
            original: logo_png(900, "a"),
        }
    )
    res = discover_logo(subject(), fetcher)
    assert res.chosen is not None
    assert res.chosen.source_url == original
    assert res.chosen.width == 900
    assert res.similar["origin"] == "url_variant"
    assert res.similar["reason"] == "resized"


def test_400px_logo_is_small_and_triggers_similar_search():
    seed = decode_image(
        logo_png(400, "a"), source_url="https://cdn.example.test/icon.webp", method="logo_cdn"
    )
    assert seed is not None
    assert seed.max_dim == 400
    assert seed.is_small is True


def test_similar_search_finds_high_res_web_match_with_content_crop():
    def wide_logo(width, height, box, opaque):
        color = (255, 255, 255, 255) if opaque else (0, 0, 0, 0)
        img = Image.new("RGBA", (width, height), color)
        draw = ImageDraw.Draw(img)
        x0, y0, x1, y1 = box
        w, h = x1 - x0, y1 - y0
        draw.rectangle([x0, y0, x0 + w // 2, y1], fill=(27, 81, 164, 255))
        draw.rectangle([x0 + w // 2, y0 + h // 2, x1, y1], fill=(234, 28, 45, 255))
        draw.rectangle([x0 + w // 4, y0 + h // 4, x0 + 3 * w // 4, y0 + 3 * h // 4], fill="white")
        buf = io.BytesIO()
        img.save(buf, "PNG")
        return buf.getvalue()

    small = wide_logo(200, 200, (20, 70, 180, 130), True)
    large = wide_logo(1000, 500, (50, 100, 950, 440), False)
    seed = decode_image(small, source_url="https://cdn.example.test/icon.png", method="logo_cdn")
    assert seed is not None and seed.is_small
    sub = subject(website="https://city.example.gov")
    query = f'"{sub.name}" {sub.state} official city logo'
    bing_url = "https://www.bing.com/images/search?q=" + quote_plus(query) + "&form=HDRSC2"
    page = "https://gallery.example.test/city-logo"
    murl = "https://img.example.test/city-logo-large.png"
    payload = json.dumps({"murl": murl, "purl": page}).replace('"', "&quot;")
    fetcher = FakeFetcher(
        {
            bing_url: f'<a m="{payload}"></a>'.encode(),
            murl: large,
        }
    )
    best, info = city_logos.similar_image_search(sub, seed, [], fetcher)
    assert best is not None and best.width == 1000
    assert info["origin"] == "web_image_search"
    assert info["upgraded"] is True
    assert best.source_page_url == page
    assert info["distance"] <= city_logos.SIMILAR_HASH_MAX_DISTANCE


def test_similar_search_rejects_dissimilar_large_image():
    home = (
        b"<html><body><header><a href='/'><img class='header-site-logo' "
        b"src='/logo-120x120.png' alt='City logo'></a></header></body></html>"
    )
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            "https://city.example.gov/logo-120x120.png": logo_png(120, "a"),
            "https://city.example.gov/logo.png": logo_png(800, "b"),
        }
    )
    res = discover_logo(subject(), fetcher)
    assert res.chosen is not None
    assert res.chosen.width == 120
    assert res.similar["attempted"] is True
    assert res.similar.get("upgraded") is None
    assert res.similar["match_count"] == 0


# ---------------------------------------------------------------------------
# Refresh trigger, approval, source URLs, overrides, seals
# ---------------------------------------------------------------------------


def test_unchanged_source_does_not_propose(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    old = logo_png(800, "a")
    old_url = "https://city.example.gov/old-logo.png"
    _seed_approved(store, subj, old, old_url)
    fetcher = FakeFetcher({old_url: old})
    results = run_refresh(store, [subj], fetcher, now=NOW)
    assert [r.status for r in results] == ["unchanged"]
    assert store.list_proposals() == []
    assert store.approved(subj.key)["source_url"] == old_url


def test_changed_source_triggers_chain_and_writes_review_proposal(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    old = logo_png(800, "a")
    new = logo_png(800, "b")
    old_url = "https://city.example.gov/old-logo.png"
    entry = _seed_approved(store, subj, old, old_url)
    approved_before = json.loads(store.manifest_path.read_text())
    assert entry["source_url"] == old_url
    assert entry["source_sha256"] == city_logos.sha256_hex(old)

    home = (
        b"<html><body><header><a href='/'><img class='header-site-logo' "
        b"src='/new-logo.png' alt='City logo'></a></header></body></html>"
    )
    fetcher = FakeFetcher(
        {
            old_url: new,
            "https://city.example.gov": home,
            "https://city.example.gov/new-logo.png": new,
        }
    )
    results = run_refresh(store, [subj], fetcher, now=NOW)
    assert results[0].status == "source_changed_proposed"
    assert results[0].method == "site_crawl"
    assert results[0].source_url == "https://city.example.gov/new-logo.png"

    # Approved image and manifest stay unchanged until review.
    assert json.loads(store.manifest_path.read_text()) == approved_before
    assert (store.logo_dir / f"{subj.key}.png").read_bytes() == (
        decode_image(old, source_url=old_url, method="site_crawl").png_bytes
    )
    proposals = store.list_proposals()
    assert len(proposals) == 1
    p = proposals[0]
    assert p["reason"] == "source_changed"
    assert p["source_url"] == "https://city.example.gov/new-logo.png"
    assert p["previous"]["active"] == "approved"
    assert p["previous"]["source_url"] == old_url
    assert p["previous"]["check"]["source_sha256"] == city_logos.sha256_hex(new)

    # Approval installs the reviewed image with its new source URL.
    entry2 = store.approve(subj.entity, approved_by="reviewer", approval_ref="ops#1", now=NOW)
    assert entry2["source_url"] == "https://city.example.gov/new-logo.png"
    new_png = decode_image(
        new, source_url="https://city.example.gov/new-logo.png", method="site_crawl"
    ).png_bytes
    assert entry2["sha256"] == city_logos.sha256_hex(new_png)
    assert entry2["approved_by"] == "reviewer"
    assert store.list_proposals() == []
    assert store.approved(subj.key)["source_url"] == "https://city.example.gov/new-logo.png"


def test_unreachable_source_keeps_approved_logo(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    old_url = "https://city.example.gov/old-logo.png"
    _seed_approved(store, subj, logo_png(800, "a"), old_url)
    results = run_refresh(store, [subj], FakeFetcher({}), now=NOW)
    assert [r.status for r in results] == ["source_unreachable"]
    assert store.list_proposals() == []
    assert store.approved(subj.key)["source_url"] == old_url


def test_approve_saves_image_and_source_url_without_touching_seal(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    seal = store.seal_dir / f"{subj.key}.png"
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_bytes(b"OLD SEAL BYTES")
    img = logo_png(800, "a")
    url = "https://city.example.gov/logo.png"
    entry = _seed_approved(store, subj, img, url)

    assert seal.read_bytes() == b"OLD SEAL BYTES"  # existing seal is never edited
    saved = store.logo_dir / f"{subj.key}.png"
    assert saved.exists()
    assert entry["image"] == store._rel(saved)
    assert entry["source_url"] == url
    assert entry["width"] == 800 and entry["height"] == 800
    assert entry["sha256"] == city_logos.sha256_hex(saved.read_bytes())
    assert entry["approved_at"] == "2026-12-26T12:00:00+00:00"
    manifest = json.loads(store.manifest_path.read_text())
    assert manifest["logos"][subj.key]["source_url"] == url
    # Approved logo wins over the legacy seal for cover art.
    assert resolve_logo_path(dallas_city(), store=store) == saved.resolve()


def test_operator_override_wins_without_overwriting_approved_logo(tmp_path, monkeypatch):
    store = LogoStore(tmp_path)
    subj = subject()
    old_url = "https://city.example.gov/logo.png"
    approved_entry = _seed_approved(store, subj, logo_png(800, "a"), old_url)
    approved_path = store.logo_dir / f"{subj.key}.png"
    approved_bytes = approved_path.read_bytes()
    seal = store.seal_dir / f"{subj.key}.png"
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_bytes(b"OLD SEAL BYTES")

    override_file = tmp_path / "operator-logo.png"
    override_bytes = logo_png(600, "b")
    override_file.write_bytes(override_bytes)
    override_url = "https://city.example.gov/operator-logo.png"
    entry = store.add_override(
        subj,
        override_file,
        source_url=override_url,
        note="operator picked this",
        added_by="eric",
        now=NOW,
    )
    override_path = store.logo_dir / "overrides" / f"{subj.key}.png"
    expected = decode_image(override_bytes, source_url=override_url, method="operator_override")
    assert expected is not None
    assert entry["source_url"] == override_url
    assert entry["note"] == "operator picked this"
    assert entry["image"] == store._rel(override_path)
    assert override_path.read_bytes() == expected.png_bytes
    assert approved_path.read_bytes() == approved_bytes
    assert approved_entry["image"] == store._rel(approved_path)
    overrides = yaml.safe_load(store.overrides_path.read_text())
    assert overrides[subj.entity]["source_url"] == override_url
    assert overrides[subj.entity]["dhash"] == entry["dhash"]
    assert seal.read_bytes() == b"OLD SEAL BYTES"

    # Override beats approved logo and legacy seal, and its pixels are the override image.
    resolved = resolve_logo_path(dallas_city(), store=store)
    assert resolved == override_path.resolve()
    assert resolved is not None and resolved.read_bytes() == expected.png_bytes

    # Cover art resolution uses the default store; point it at this tmp tree.
    monkeypatch.setattr(city_logos, "ROOT", tmp_path)
    monkeypatch.setattr(city_logos, "LOGO_DIR", store.logo_dir)
    monkeypatch.setattr(city_logos, "MANIFEST_PATH", store.manifest_path)
    monkeypatch.setattr(city_logos, "OVERRIDES_PATH", store.overrides_path)
    monkeypatch.setattr(city_logos, "SEAL_DIR", store.seal_dir)
    assert seal_path(dallas_city()) == override_path.resolve()


def test_refresh_proposes_for_city_with_existing_seal_without_changing_it(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    seal = store.seal_dir / f"{subj.key}.png"
    seal.parent.mkdir(parents=True, exist_ok=True)
    seal.write_bytes(b"OLD SEAL BYTES")
    home = (
        b"<html><body><header><a href='/'><img class='header-site-logo' "
        b"src='/logo.png' alt='City logo'></a></header></body></html>"
    )
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            "https://city.example.gov/logo.png": logo_png(800, "a"),
        }
    )
    results = run_refresh(store, [subj], fetcher, now=NOW)
    assert results[0].status == "proposed"
    assert seal.read_bytes() == b"OLD SEAL BYTES"
    proposals = store.list_proposals()
    assert len(proposals) == 1
    assert proposals[0]["reason"] == "existing_seal_review"
    assert store.approved(subj.key) is None


def _seal_search_responses(title: str, thumb_url: str, img: bytes) -> dict[str, bytes]:
    images = {
        "query": {
            "pages": {
                "1": {
                    "images": [
                        {"title": "File:Flag of Dallas.svg"},
                        {"title": title},
                    ]
                }
            }
        }
    }
    info = {
        "query": {
            "pages": {
                "1": {
                    "imageinfo": [
                        {
                            "thumburl": thumb_url,
                            "descriptionurl": "https://en.wikipedia.org/wiki/File:Seal_of_Dallas,_Texas.svg",
                        }
                    ]
                }
            }
        }
    }
    images_url = (
        city_logos.WIKIPEDIA_API
        + "?"
        + urlencode(
            {
                "action": "query",
                "titles": "Dallas, Texas",
                "prop": "images",
                "imlimit": "500",
                "redirects": "1",
                "format": "json",
            }
        )
    )
    info_url = (
        city_logos.WIKIPEDIA_API
        + "?"
        + urlencode(
            {
                "action": "query",
                "titles": title,
                "prop": "imageinfo",
                "iiprop": "url",
                "iiurlwidth": "1000",
                "format": "json",
            }
        )
    )
    return {
        images_url: json.dumps(images).encode(),
        info_url: json.dumps(info).encode(),
        thumb_url: img,
    }


def test_seal_search_finds_wikipedia_commons_seal_option():
    title = "File:Seal of Dallas, Texas.svg"
    thumb_url = "https://upload.wikimedia.org/dallas-seal.png"
    img = logo_png(800, "b")
    fetcher = FakeFetcher(_seal_search_responses(title, thumb_url, img))
    res = discover_seal_search(subject(), fetcher)
    assert res.candidate is not None
    assert res.method == "seal_search"
    assert res.candidate.source_url == thumb_url
    assert res.candidate.source_page_url == (
        "https://en.wikipedia.org/wiki/File:Seal_of_Dallas,_Texas.svg"
    )
    assert res.candidate.width == 800
    assert "Seal of Dallas, Texas.svg" in res.candidate.context
    assert any(a.get("status") == "found" for a in res.attempts)


def test_refresh_adds_seal_search_option_for_new_city_and_allows_approval(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    home = (
        b"<html><body><header><a href='/'><img class='header-site-logo' "
        b"src='/logo.png' alt='City logo'></a></header></body></html>"
    )
    title = "File:Seal of Dallas, Texas.svg"
    thumb_url = "https://upload.wikimedia.org/dallas-seal.png"
    seal_img = logo_png(800, "b")
    responses = {
        "https://city.example.gov": home,
        "https://city.example.gov/logo.png": logo_png(800, "a"),
        **_seal_search_responses(title, thumb_url, seal_img),
    }
    fetcher = FakeFetcher(responses)
    results = run_refresh(store, [subj], fetcher, now=NOW)
    assert results[0].status == "proposed"
    proposal = store.list_proposals()[0]
    assert [o["method"] for o in proposal["options"]] == ["site_crawl", "seal_search"]
    seal_opt = proposal["options"][-1]
    assert seal_opt["id"] == 2 and seal_opt["recommended"] is False
    assert seal_opt["source_url"] == thumb_url
    pdir = store.proposal_dir(subj.key)
    assert (pdir / seal_opt["image"]).exists()
    assert (pdir / seal_opt["covers"]["normal"]).exists()
    assert (pdir / seal_opt["covers"]["duotone"]).exists()
    assert not (store.seal_dir / f"{subj.key}.png").exists()

    entry = store.approve(subj.entity, option="2", approved_by="reviewer", now=NOW)
    assert entry["method"] == "seal_search"
    assert entry["source_url"] == thumb_url
    assert city_logos.check_source(entry, FakeFetcher({thumb_url: seal_img}))[0] == "unchanged"


def test_proposal_shows_all_three_method_options_and_approves_selected(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject()
    home = (
        b"<html><head><meta property='og:image' content='/meta-logo.png'></head>"
        b"<body><header><a href='/'><img class='header-site-logo' "
        b"src='/crawl-logo.png' alt='City logo'></a></header></body></html>"
    )
    brandfetch = json.dumps(
        [
            {
                "domain": "city.example.gov",
                "icon": "https://cdn.brandfetch.io/abc/w/128/h/128/icon.webp",
            }
        ]
    ).encode()
    fetcher = FakeFetcher(
        {
            "https://city.example.gov": home,
            "https://city.example.gov/crawl-logo.png": logo_png(800, "a"),
            "https://city.example.gov/meta-logo.png": logo_png(512, "b"),
            "https://api.brandfetch.io/v2/search/city.example.gov": brandfetch,
            "https://cdn.brandfetch.io/abc/w/512/h/512/icon.webp": logo_png(500, "b"),
        }
    )
    results = run_refresh(store, [subj], fetcher, now=NOW)
    assert results[0].status == "proposed"
    proposal = store.list_proposals()[0]
    assert proposal["label"] == "Dallas, TX"
    options = proposal["options"]
    assert [o["method"] for o in options] == ["site_crawl", "site_metadata", "logo_cdn"]
    assert options[0]["recommended"] is True
    assert options[1]["recommended"] is False
    assert options[0]["aspect"] == "square"
    assert options[2]["aspect_ratio"] == 1.0
    pdir = store.proposal_dir(subj.key)
    assert (pdir / options[1]["image"]).exists()
    for opt in options:
        assert {"normal", "duotone"} <= set(opt["covers"])
        assert (pdir / opt["covers"]["normal"]).exists()
        assert (pdir / opt["covers"]["duotone"]).exists()
        assert set(opt["palette"]) == {
            "primary",
            "accent",
            "duotone_dark",
            "duotone_light",
        }
        assert isinstance(opt["light_logo"], bool)

    # Select a non-recommended method option by number, with duotone on.
    entry = store.approve(subj.entity, option="2", duotone=True, approved_by="reviewer", now=NOW)
    assert entry["method"] == "site_metadata"
    assert entry["source_url"] == "https://city.example.gov/meta-logo.png"
    assert entry["width"] == 512
    assert entry["duotone"] is True
    selected = decode_image(
        logo_png(512, "b"),
        source_url="https://city.example.gov/meta-logo.png",
        method="site_metadata",
    )
    assert (store.logo_dir / f"{subj.key}.png").read_bytes() == selected.png_bytes


def test_light_logo_option_gets_a_brand_tile_preview(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject(colors=("#082a55", "#990c22"))
    img = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle([80, 80, 320, 320], fill=(255, 255, 255, 127))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    cand = decode_image(
        buf.getvalue(), source_url="https://city.example.gov/logo.png", method="site_crawl"
    )
    assert cand is not None
    proposal = store.save_proposal(subj, cand, reason="no_approved_logo", now=NOW)
    opt = proposal["options"][0]
    assert opt["light_logo"] is True
    assert opt["covers"]["logo"] == "covers/option-1-logo.png"
    pdir = store.proposal_dir(subj.key)
    preview = Image.open(pdir / opt["covers"]["logo"]).convert("RGB")
    assert preview.getpixel((0, 0)) == (0x08, 0x2A, 0x55)
    assert preview.getpixel((200, 200)) != (0x08, 0x2A, 0x55)


def test_opaque_background_logo_is_not_marked_as_a_light_tile_logo(tmp_path):
    store = LogoStore(tmp_path)
    subj = subject(colors=("#082a55", "#990c22"))
    img = Image.new("RGBA", (400, 400), (254, 254, 254, 255))
    ImageDraw.Draw(img).rectangle([120, 120, 280, 280], fill=(10, 60, 140, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    cand = decode_image(
        buf.getvalue(), source_url="https://city.example.gov/logo.png", method="site_crawl"
    )
    assert cand is not None
    proposal = store.save_proposal(subj, cand, reason="no_approved_logo", now=NOW)
    opt = proposal["options"][0]
    assert opt["light_logo"] is False
    assert "logo" not in opt["covers"]


def test_guarded_fetcher_rejects_unsafe_urls():
    with pytest.raises(SecurityError):
        GuardedFetcher().get("file:///etc/passwd")


def test_guarded_fetcher_retries_blocked_site_with_library_user_agent(monkeypatch):
    from citypods.http import LIBRARY_USER_AGENT

    class Response:
        def __init__(self, status: int, url: str):
            self.status_code = status
            self.content = b"<html></html>" if status == 200 else b"blocked"
            self.url = url

    class Session:
        def __init__(self):
            self.headers_seen: list[dict | None] = []

        def get(self, url, *, timeout=None, headers=None):
            self.headers_seen.append(headers)
            if headers and headers.get("User-Agent") == LIBRARY_USER_AGENT:
                return Response(200, url)
            return Response(403, url)

    monkeypatch.setattr(city_logos, "validate_source_url", lambda *a, **k: None)
    session = Session()
    fetcher = GuardedFetcher(session)
    first = fetcher.get("https://city.example.gov/")
    assert first.status == 200
    assert session.headers_seen == [None, {"User-Agent": LIBRARY_USER_AGENT}]
    second = fetcher.get("https://city.example.gov/logo.png")
    assert second.status == 200
    assert session.headers_seen[-1] == {"User-Agent": LIBRARY_USER_AGENT}


def test_guarded_fetcher_uses_descriptive_wikimedia_user_agent(monkeypatch):
    class Response:
        def __init__(self, status: int, url: str):
            self.status_code = status
            self.content = b"{}" if status == 200 else b"blocked"
            self.url = url

    class Session:
        def __init__(self):
            self.headers_seen: list[dict | None] = []

        def get(self, url, *, timeout=None, headers=None):
            self.headers_seen.append(headers)
            return Response(200, url)

    monkeypatch.setattr(city_logos, "validate_source_url", lambda *a, **k: None)
    session = Session()
    fetcher = GuardedFetcher(session)
    fetcher.get("https://en.wikipedia.org/w/api.php")
    fetcher.get("https://upload.wikimedia.org/logo.png")
    expected = {"User-Agent": city_logos.WIKIMEDIA_USER_AGENT}
    assert session.headers_seen == [expected, expected]


def test_color_change_with_same_dhash_is_not_treated_as_reencode(tmp_path):
    def solid(fill: str, fmt: str = "PNG") -> bytes:
        img = Image.new("RGB", (400, 400), "white")
        ImageDraw.Draw(img).rectangle([40, 40, 360, 360], fill=fill)
        buf = io.BytesIO()
        img.save(buf, fmt, quality=95) if fmt == "JPEG" else img.save(buf, fmt)
        return buf.getvalue()

    store = LogoStore(tmp_path)
    subj = subject()
    url = "https://city.example.gov/logo.png"
    red_png = solid("#ff0000")
    approved = _seed_approved(store, subj, red_png, url)

    reencoded, _ = city_logos.check_source(approved, FakeFetcher({url: solid("#ff0000", "JPEG")}))
    assert reencoded == "unchanged_reencoded"

    changed, _ = city_logos.check_source(approved, FakeFetcher({url: solid("#008200")}))
    assert changed == "source_changed"


def test_svg_rendering_rejects_external_resources():
    assert not city_logos._svg_is_self_contained(
        b'<svg xmlns="http://www.w3.org/2000/svg"><image href="http://127.0.0.1:8765/logo.png"/></svg>'
    )
    assert not city_logos._svg_is_self_contained(
        b'<svg xmlns="http://www.w3.org/2000/svg"><style>@import url(https://evil.test/x.css);</style></svg>'
    )
    assert not city_logos._svg_is_self_contained(
        b'<svg xmlns="http://www.w3.org/2000/svg"><rect fill="url(https://evil.test/x.svg#a)"/></svg>'
    )
    assert city_logos._svg_is_self_contained(
        b'<svg xmlns="http://www.w3.org/2000/svg"><defs><linearGradient id="g"/></defs>'
        b'<rect fill="url(#g)"/></svg>'
    )
    assert (
        city_logos._render_svg_png(
            b'<svg xmlns="http://www.w3.org/2000/svg"><image href="http://127.0.0.1:8765/logo.png"/></svg>'
        )
        is None
    )


def test_svg_rendering_prefers_rsvg_convert_when_available(monkeypatch):
    class Result:
        returncode = 0

    calls: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        return "/usr/bin/rsvg-convert" if name == "rsvg-convert" else None

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"png-bytes")
        return Result()

    monkeypatch.setattr(city_logos.shutil, "which", fake_which)
    monkeypatch.setattr(city_logos.subprocess, "run", fake_run)
    svg = b'<svg xmlns="http://www.w3.org/2000/svg"><rect width="1" height="1"/></svg>'
    assert city_logos._render_svg_png(svg) == b"png-bytes"
    assert calls and calls[0][0] == "/usr/bin/rsvg-convert"
    assert "-w" not in calls[0] and "-h" not in calls[0]


def test_svg_rendering_upscales_small_svg_to_high_resolution(monkeypatch):
    class Result:
        returncode = 0

    calls: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        return "/usr/bin/rsvg-convert" if name == "rsvg-convert" else None

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"png-bytes")
        return Result()

    monkeypatch.setattr(city_logos.shutil, "which", fake_which)
    monkeypatch.setattr(city_logos.subprocess, "run", fake_run)
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="64" height="48" '
        b'viewBox="0 0 64 48"><rect width="1" height="1"/></svg>'
    )
    assert city_logos._render_svg_png(svg) == b"png-bytes"
    assert calls and calls[0][0] == "/usr/bin/rsvg-convert"
    assert "-w" in calls[0] and calls[0][calls[0].index("-w") + 1] == "1024"
    assert "-h" in calls[0] and calls[0][calls[0].index("-h") + 1] == "768"


def test_svg_render_size_falls_back_to_viewbox_when_sized_in_percent():
    svg = (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" '
        b'viewBox="0 0 512 256"></svg>'
    )
    assert city_logos._svg_render_size(svg) == (1024, 512)


def test_manifest_icon_resolves_against_manifest_url():
    site = "https://city.example.gov"
    home = (
        b"<html><head><link rel='manifest' href='/assets/site.webmanifest'></head>"
        b"<body></body></html>"
    )
    manifest = json.dumps({"icons": [{"src": "logo.png", "sizes": "512x512"}]}).encode()
    fetcher = FakeFetcher(
        {
            site: home,
            f"{site}/assets/site.webmanifest": manifest,
            f"{site}/assets/logo.png": logo_png(512, "a"),
        }
    )
    res = discover_site_metadata(subject(), fetcher)
    assert res.candidate is not None
    assert res.candidate.source_url == f"{site}/assets/logo.png"
