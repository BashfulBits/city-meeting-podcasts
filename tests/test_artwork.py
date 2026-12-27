"""Tests for cover-art generation."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageChops, ImageDraw

from citypods.artwork import (
    DUOTONE_MIN_CONTRAST,
    _contrast,
    _contrast_ratio,
    _hex_to_rgb,
    _resolve_colors,
    banner_title,
    is_light_logo,
    logo_background_color,
    palette_from_colors,
    palette_hex,
    render_cover,
    render_logo_cover,
    two_tone_logo,
)
from citypods.config import load_city_configs, load_site_config
from citypods.models import City


def _city(colors=None):
    return City(
        slug="dallas-tx-city-council",
        provider="swagit",
        source={"list_url": "x", "body": "City Council"},
        podcast_title="Dallas: City Council",
        podcast_author="City of Dallas, TX",
        podcast_email="",
        podcast_description="d",
        state="TX",
        colors=colors or [],
    )


def test_render_cover_is_1400_jpeg(tmp_path):
    dest = tmp_path / "art.jpg"
    render_cover(_city(), dest)
    img = Image.open(dest)
    assert img.size == (1400, 1400)
    assert img.format == "JPEG"


def test_hex_parsing_and_contrast():
    assert _hex_to_rgb("#ffffff") == (255, 255, 255)
    assert _hex_to_rgb("#fff") == (255, 255, 255)
    assert _hex_to_rgb("002b5c") == (0, 43, 92)
    assert _contrast((255, 255, 255)) == (20, 20, 20)  # dark text on light bg
    assert _contrast((10, 10, 10)) == (255, 255, 255)  # light text on dark bg


def test_resolve_colors_uses_config_then_derives():
    primary, accent = _resolve_colors(_city(colors=["#002b5c", "#b8860b"]))
    assert primary == (0, 43, 92) and accent == (184, 134, 11)
    # No colors -> deterministic (stable, non-mono) derivation.
    a = _resolve_colors(_city())
    b = _resolve_colors(_city())
    assert a == b and a[0] != (0, 0, 0)


def test_banner_title_drops_the_repeated_city_name():
    assert (
        banner_title("City of Fort Worth, TX", "Fort Worth \u2014 All Meetings") == "All Meetings"
    )
    assert (
        banner_title("Travis County, TX", "Travis County Commissioners Court")
        == "Commissioners Court"
    )
    assert banner_title("City of Dallas, TX", "Dallas: City Council") == "City Council"
    assert banner_title("City of Dallas, TX", "Other Board") == "Other Board"
    assert (
        banner_title("City of Dallas, TX", "Dallas: City Council", "City Council") == "City Council"
    )


def test_light_logo_renders_on_a_brand_color_tile(tmp_path):
    logo = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    draw = ImageDraw.Draw(logo)
    draw.rectangle([20, 20, 180, 80], fill=(255, 255, 255, 255))
    assert is_light_logo(logo) is True
    src = tmp_path / "white-logo.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Arlington, TX",
        feed_title="Arlington \u2014 All Meetings",
        colors=["#082a55", "#990c22"],
    )
    img = Image.open(dest)
    assert img.size == (1400, 1400)
    tile_px = img.getpixel((300, 250))
    assert tile_px != (255, 255, 255)
    assert tile_px[2] > tile_px[0]  # navy brand tile, not a blank white card


def test_semi_transparent_white_logo_is_light_and_uses_a_tile(tmp_path):
    logo = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rectangle([20, 20, 180, 80], fill=(255, 255, 255, 127))
    assert is_light_logo(logo) is True
    src = tmp_path / "faded-white.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Arlington, TX",
        feed_title="Arlington \u2014 All Meetings",
        colors=["#082a55", "#990c22"],
    )
    img = Image.open(dest)
    tile_px = img.getpixel((300, 250))
    assert tile_px[2] > tile_px[0]
    assert tile_px != (255, 255, 255)


def test_opaque_white_logo_background_fills_the_card_without_a_tile(tmp_path):
    logo = Image.new("RGBA", (400, 400), (254, 254, 254, 255))
    ImageDraw.Draw(logo).rectangle([80, 80, 320, 320], fill=(10, 60, 140, 255))
    assert logo_background_color(logo) == (254, 254, 254)
    src = tmp_path / "white-card.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Dallas, TX",
        feed_title="Dallas \u2014 City Council",
        colors=["#87a390", "#1a3b7f"],
    )
    img = Image.open(dest)
    tile_px = img.getpixel((300, 100))
    assert all(abs(channel - 254) <= 4 for channel in tile_px)
    logo_px = img.getpixel((700, 400))
    assert logo_px[2] > logo_px[0]


def test_transparent_padded_white_logo_card_fills_without_a_tile(tmp_path):
    logo = Image.new("RGBA", (877, 587), (0, 0, 0, 0))
    draw = ImageDraw.Draw(logo)
    draw.rectangle([145, 0, 732, 586], fill=(255, 255, 255, 255))
    draw.rectangle([300, 200, 500, 380], fill=(3, 86, 164, 255))
    draw.rectangle([500, 300, 680, 380], fill=(239, 59, 67, 255))
    assert logo_background_color(logo) == (255, 255, 255)
    src = tmp_path / "padded-white-card.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Denton, TX",
        feed_title="Denton \u2014 City Council",
        colors=["#03428b", "#94a1b9"],
    )
    img = Image.open(dest)
    tile_px = img.getpixel((300, 100))
    assert all(abs(channel - 255) <= 4 for channel in tile_px)
    logo_px = img.getpixel((592, 431))
    assert logo_px[2] > logo_px[0]


def test_feathered_white_card_edge_still_counts_as_background(tmp_path):
    logo = Image.new("RGBA", (400, 300), (255, 255, 255, 255))
    alpha = logo.getchannel("A")
    edge = Image.new("L", (400, 300), 255)
    edge_px = edge.load()
    for x in range(400):
        edge_px[x, 0] = 167
        edge_px[x, 299] = 167
    for y in range(300):
        edge_px[0, y] = 167
        edge_px[399, y] = 167
    logo.putalpha(edge)
    ImageDraw.Draw(logo).rectangle([120, 70, 280, 230], fill=(180, 20, 30, 255))
    assert logo.getchannel("A").getpixel((0, 0)) == 167
    assert alpha.getpixel((100, 100)) == 255
    assert logo_background_color(logo) == (255, 255, 255)
    src = tmp_path / "feathered-white-card.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of San Antonio, TX",
        feed_title="San Antonio \u2014 Audit Committee",
        colors=["#8b0e04", "#038391"],
    )
    img = Image.open(dest)
    tile_px = img.getpixel((300, 100))
    assert all(abs(channel - 255) <= 4 for channel in tile_px)
    logo_px = img.getpixel((640, 430))
    assert logo_px[0] > logo_px[2]
    duotone = two_tone_logo(logo, (0x8B, 0x0E, 0x04), (0x03, 0x83, 0x91))
    assert duotone.getpixel((100, 100))[3] == 0
    assert duotone.getpixel((200, 150))[:3] == (0x8B, 0x0E, 0x04)


def test_wide_short_logo_fills_the_cover_width(tmp_path):
    logo = Image.new("RGBA", (1200, 630), (255, 255, 255, 255))
    ImageDraw.Draw(logo).rectangle([200, 260, 999, 369], fill=(0, 62, 135, 255))
    src = tmp_path / "wide-padded.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Dallas, TX",
        feed_title="Dallas \u2014 City Council",
        colors=["#003e87", "#acc0d7"],
    )
    top = Image.open(dest).convert("RGB").crop((0, 0, 1400, 970))
    diff = ImageChops.difference(top, Image.new("RGB", top.size, (255, 255, 255)))
    bbox = diff.convert("L").point(lambda value: 255 if value > 60 else 0).getbbox()
    assert bbox is not None and bbox[0] >= 100 and bbox[2] <= 1300
    assert bbox[2] - bbox[0] >= 1100


def test_wide_short_light_logo_fills_the_tile_width(tmp_path):
    logo = Image.new("RGBA", (800, 100), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rectangle([0, 20, 799, 79], fill=(255, 255, 255, 255))
    src = tmp_path / "wide-white.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Arlington, TX",
        feed_title="Arlington \u2014 City Council",
        colors=["#082a55", "#990c22"],
    )
    top = Image.open(dest).convert("RGB").crop((0, 0, 1400, 970))
    xs = [
        x
        for x in range(110, 1290, 2)
        for y in range(100, 860, 10)
        if all(channel >= 245 for channel in top.getpixel((x, y)))
    ]
    assert xs and max(xs) - min(xs) >= 1000


def test_solid_white_logo_has_no_background_color():
    logo = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    ImageDraw.Draw(logo).rectangle([20, 20, 180, 80], fill=(255, 255, 255, 255))
    assert logo_background_color(logo) is None
    assert is_light_logo(logo) is True


def test_opaque_colored_logo_background_fills_the_card(tmp_path):
    logo = Image.new("RGBA", (400, 400), (0, 62, 135, 255))
    ImageDraw.Draw(logo).rectangle([80, 80, 320, 320], fill=(255, 255, 255, 255))
    assert logo_background_color(logo) == (0, 62, 135)
    src = tmp_path / "blue-card.png"
    logo.save(src)
    dest = tmp_path / "cover.jpg"
    render_logo_cover(
        src,
        dest,
        author="City of Dallas, TX",
        feed_title="Dallas \u2014 City Council",
        colors=["#003e87", "#acc0d7"],
    )
    img = Image.open(dest)
    tile_px = img.getpixel((300, 100))
    assert all(abs(a - b) <= 4 for a, b in zip(tile_px, (0, 62, 135), strict=True))


def test_logo_palette_uses_brand_colors_for_monochrome_logo():
    from citypods.artwork import logo_palette

    logo = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    draw = ImageDraw.Draw(logo)
    draw.rectangle([0, 0, 199, 199], fill=(25, 38, 80, 255))
    draw.rectangle([40, 40, 160, 160], fill=(98, 107, 136, 255))
    palette = logo_palette(logo, ["#070353", "#eecc1e"], seed="Waco")
    assert palette_hex(palette)["primary"] == "#070353"
    assert palette_hex(palette)["accent"] == "#eecc1e"


def test_logo_palette_keeps_a_distinct_logo_accent():
    from citypods.artwork import logo_palette

    logo = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    draw = ImageDraw.Draw(logo)
    draw.rectangle([0, 0, 199, 199], fill=(25, 38, 80, 255))
    draw.rectangle([100, 100, 190, 190], fill=(238, 204, 30, 255))
    palette = logo_palette(logo, ["#070353", "#eecc1e"], seed="Waco")
    assert palette_hex(palette)["primary"] == "#070353"
    assert palette_hex(palette)["accent"] == "#eecc1e"


def test_duotone_uses_city_brand_color_scheme(tmp_path):
    from citypods.artwork import logo_palette

    logo = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    draw = ImageDraw.Draw(logo)
    draw.rectangle([10, 10, 190, 190], fill=(195, 63, 61, 255))
    palette = logo_palette(logo, ["#123456", "#abcdef"], seed="Example")
    assert palette["duotone_dark"] == (0x12, 0x34, 0x56)
    assert palette["duotone_light"] == (0xAB, 0xCD, 0xEF)
    src = tmp_path / "red-logo.png"
    logo.save(src)
    normal = tmp_path / "normal.jpg"
    duotone = tmp_path / "duotone.jpg"
    kwargs = dict(
        author="City of Example, TX",
        feed_title="Example \u2014 All Meetings",
        colors=["#123456", "#abcdef"],
    )
    render_logo_cover(src, normal, duotone=False, **kwargs)
    render_logo_cover(src, duotone, duotone=True, **kwargs)
    normal_px = Image.open(normal).convert("RGB").getpixel((700, 400))
    duotone_px = Image.open(duotone).convert("RGB").getpixel((700, 400))
    assert normal_px != duotone_px
    assert normal_px[0] > normal_px[2]  # normal cover keeps the red logo color
    assert duotone_px[2] > duotone_px[0]  # duotone maps to the city navy scheme
    band_px = Image.open(duotone).convert("RGB").getpixel((20, 1390))
    assert all(abs(a - b) <= 4 for a, b in zip(band_px, (0x12, 0x34, 0x56), strict=True))


def test_two_tone_logo_uses_city_palette_and_drops_white_background():
    logo = Image.new("RGBA", (120, 120), (255, 255, 255, 255))
    draw = ImageDraw.Draw(logo)
    draw.rectangle([20, 20, 100, 100], fill=(10, 120, 200, 255))
    draw.rectangle([45, 45, 75, 75], fill=(255, 255, 255, 255))
    out = two_tone_logo(logo, (0x12, 0x34, 0x56), (0xAB, 0xCD, 0xEF))
    assert out.getpixel((0, 0))[3] == 0  # opaque white border background is dropped
    assert out.getpixel((30, 30))[:3] == (0x12, 0x34, 0x56)
    assert out.getpixel((60, 60))[:3] == (0xAB, 0xCD, 0xEF)
    visible = {pixel[:3] for _count, pixel in out.getcolors() if pixel[3] > 0}
    assert visible == {(0x12, 0x34, 0x56), (0xAB, 0xCD, 0xEF)}


def test_every_catalog_city_duotone_palette_has_enough_contrast():
    root = Path(__file__).resolve().parents[1]
    site = load_site_config(root / "config" / "site_config.yml")
    cities = load_city_configs(root / "config", site.get("defaults", {}))
    by_entity = {}
    for city in cities:
        by_entity.setdefault(city.city_entity or city.slug, city)
    assert len(by_entity) >= 5
    for entity, city in sorted(by_entity.items()):
        palette = palette_from_colors(city.colors, city.podcast_author or city.slug)
        ratio = _contrast_ratio(palette["duotone_dark"], palette["duotone_light"])
        assert ratio >= DUOTONE_MIN_CONTRAST, f"{entity}: duotone contrast {ratio:.2f}"
