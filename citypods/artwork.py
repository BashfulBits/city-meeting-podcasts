"""Generate 1400x1400 podcast cover art per feed.

Logo precedence: an operator override (``config/city_logos.yml``), then an approved
refreshed logo (``assets/logos/manifest.json``), then the legacy committed seal
(``assets/seals/<author-key>.png``, fetched once by ``scripts/fetch_seals.py``). The
chosen mark is composited on a clean card with a colored band naming the city + board
(so each feed differs). Otherwise a colored typographic card is used. Both use the
city's two brand colors (``City.colors``), or a pleasant color derived from the name —
never stark black/white. Reviewed logos use detected colors for the normal banner and
the city's two-color palette for the duotone logo. The banner always shows the city name;
the feed-title part that repeats the city name is removed.
"""

from __future__ import annotations

import colorsys
import hashlib
import re
from collections import Counter
from collections.abc import Sequence
from functools import cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from citypods.models import City

SIZE = 1400
MARGIN = 110
FONT_DIR = Path(__file__).resolve().parent / "assets" / "fonts"
SEAL_DIR = Path(__file__).resolve().parent / "assets" / "seals"

Palette = dict[str, tuple[int, int, int]]
DUOTONE_MIN_CONTRAST = 2.0
WHITE_BG_THRESHOLD = 18
WHITE_BORDER_MIN_FRACTION = 0.4
BACKGROUND_BORDER_MIN_VISIBLE = 0.5
BACKGROUND_BORDER_MIN_SHARE = 0.6
BACKGROUND_TOLERANCE = 48
WIDE_LOGO_ASPECT = 2.0
WIDE_LOGO_PADDING = 70


def author_key(city: City) -> str:
    """Stable per-city key (seals are shared by all of a city's feeds)."""
    slug = re.sub(r"[^a-z0-9]+", "-", (city.podcast_author or "").lower())
    return re.sub(r"-+", "-", slug).strip("-")


def seal_path(city: City) -> Path | None:
    """Return the active city logo path (override, approved logo, else legacy seal)."""
    from citypods.city_logos import resolve_logo_path

    return resolve_logo_path(city)


@cache
def _font(bold: bool, size: int) -> ImageFont.FreeTypeFont:
    # CR2-CP-16: _draw_band's text-fitting loop re-requests the same (bold, size) combination
    # across renders; cache the loaded TTF instead of re-reading it from disk every call.
    name = "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"
    return ImageFont.truetype(str(FONT_DIR / name), size)


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    v = value.lstrip("#")
    if len(v) == 3:
        v = "".join(c * 2 for c in v)
    return tuple(int(v[i : i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]


def _lighten(rgb: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    return tuple(round(c + (255 - c) * amount) for c in rgb)  # type: ignore[return-value]


def _darken(rgb: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    return tuple(round(c * (1 - amount)) for c in rgb)  # type: ignore[return-value]


def _luma(rgb: tuple[int, int, int]) -> float:
    return (0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]) / 255


def _relative_luminance(rgb: tuple[int, int, int]) -> float:
    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def _contrast_ratio(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    """WCAG contrast ratio between two colors, used to keep duotone tones distinct."""
    la, lb = _relative_luminance(a), _relative_luminance(b)
    hi, lo = max(la, lb), min(la, lb)
    return (hi + 0.05) / (lo + 0.05)


def _derived_colors(seed: str) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Deterministic, pleasant primary + accent from a name (stable across runs)."""
    h = int(hashlib.sha1(seed.encode()).hexdigest(), 16)
    hue = (h % 360) / 360.0
    primary = colorsys.hls_to_rgb(hue, 0.34, 0.55)  # deep, saturated
    accent = colorsys.hls_to_rgb((hue + 0.083) % 1.0, 0.62, 0.5)  # lighter, shifted
    to8 = lambda c: tuple(round(x * 255) for x in c)  # noqa: E731
    return to8(primary), to8(accent)


def _duotone_from_colors(
    colors: Sequence[tuple[int, int, int]], primary: tuple[int, int, int]
) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Map duotone shadows/highlights onto the city brand colors, not the logo's own colors."""
    if len(colors) >= 2:
        dark, light = sorted(colors[:2], key=_luma)
    elif colors:
        dark = colors[0]
        light = _lighten(dark, 0.62)
    else:
        dark = primary if _luma(primary) < 0.6 else _darken(primary, 0.55)
        light = _lighten(primary, 0.72)
    if _luma(dark) > 0.65:
        dark = _darken(dark, 0.45)
    if _luma(light) < 0.35:
        light = _lighten(light, 0.55)
    if _luma(light) - _luma(dark) < 0.16:
        light = _lighten(light, 0.4)
    for _ in range(8):
        if _contrast_ratio(dark, light) >= DUOTONE_MIN_CONTRAST:
            break
        light = _lighten(light, 0.25)
        if _contrast_ratio(dark, light) < DUOTONE_MIN_CONTRAST:
            dark = _darken(dark, 0.15)
    return dark, light


def palette_from_colors(colors: Sequence[str], seed: str = "") -> Palette:
    """Build the cover palette from the configured city brand colors."""
    rgb = [_hex_to_rgb(c) for c in list(colors or ())[:2]]
    if len(rgb) == 2:
        primary, accent = rgb[0], rgb[1]
    elif len(rgb) == 1:
        primary, accent = rgb[0], _derived_colors(seed)[1]
    else:
        primary, accent = _derived_colors(seed)
    duotone_dark, duotone_light = _duotone_from_colors(rgb, primary)
    return _finish_palette(primary, accent, duotone_dark, duotone_light)


def _finish_palette(
    primary: tuple[int, int, int],
    accent: tuple[int, int, int],
    duotone_dark: tuple[int, int, int] | None = None,
    duotone_light: tuple[int, int, int] | None = None,
) -> Palette:
    if sum(abs(a - b) for a, b in zip(primary, accent, strict=True)) < 90:
        accent = _lighten(primary, 0.45)
    if duotone_dark is None:
        duotone_dark = primary if _luma(primary) < 0.6 else _darken(primary, 0.55)
    if duotone_light is None:
        duotone_light = _lighten(primary, 0.72)
    return {
        "primary": primary,
        "accent": accent,
        "duotone_dark": duotone_dark,
        "duotone_light": duotone_light,
    }


def _resolve_colors(city: City) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    palette = palette_from_colors(city.colors, city.podcast_author or city.slug)
    return palette["primary"], palette["accent"]


def _hue_gap(a: tuple[int, int, int], b: tuple[int, int, int]) -> float:
    ha = colorsys.rgb_to_hls(*(channel / 255 for channel in a))[0] * 360
    hb = colorsys.rgb_to_hls(*(channel / 255 for channel in b))[0] * 360
    gap = abs(ha - hb)
    return min(gap, 360 - gap)


def _saturation(rgb: tuple[int, int, int]) -> float:
    return colorsys.rgb_to_hls(*(channel / 255 for channel in rgb))[2]


def logo_palette(logo: Image.Image, colors: Sequence[str] = (), seed: str = "") -> Palette:
    """Normal banner uses detected logo colors; duotone uses the city palette."""
    base = palette_from_colors(colors, seed)
    detected = [_hex_to_rgb(value) for value in dominant_colors(logo, 4)]
    if not detected:
        return base
    primary = detected[0]
    if colors and _hue_gap(primary, base["primary"]) <= 35:
        primary = base["primary"]
    accent = next(
        (
            cand
            for cand in detected[1:]
            if _saturation(cand) >= 0.25 and _hue_gap(cand, primary) >= 25
        ),
        base["accent"],
    )
    return _finish_palette(primary, accent, base["duotone_dark"], base["duotone_light"])


def palette_hex(palette: Palette) -> dict[str, str]:
    return {name: f"#{r:02x}{g:02x}{b:02x}" for name, (r, g, b) in palette.items()}


def _contrast(bg: tuple[int, int, int]) -> tuple[int, int, int]:
    # Relative luminance -> black or white text for legibility.
    lum = _luma(bg)
    return (20, 20, 20) if lum > 0.6 else (255, 255, 255)


def _wrap(draw, text, font, max_width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = f"{cur} {w}".strip()
        if draw.textlength(trial, font=font) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def banner_title(author: str, feed_title: str, body: str = "") -> str:
    """Return the feed-title part that stays once the city name is shown separately."""
    body = (body or "").strip()
    if body:
        return body
    title = (feed_title or "").strip()
    if not title:
        return author or ""
    label = re.sub(r"^city of\s+", "", (author or "").strip(), flags=re.I)
    label = re.sub(r",\s*[A-Z]{2}$", "", label, flags=re.I).strip().lower()
    for sep in (" \u2014 ", " \u2013 ", ": ", " - "):
        if sep not in title:
            continue
        left, right = title.split(sep, 1)
        if right.strip() and left.strip().lower() == label:
            return right.strip()
    if label and title.lower().startswith(label + " "):
        rest = title[len(label) :].strip()
        if rest:
            return rest
    return title


def is_light_logo(logo: Image.Image) -> bool:
    """True when a logo's visible pixels are light (white logos vanish on a white card)."""
    rgba = logo.convert("RGBA")
    px = rgba.load()
    total = weight = 0
    step = max(1, min(rgba.size) // 60)
    for y in range(0, rgba.height, step):
        for x in range(0, rgba.width, step):
            r, g, b, a = px[x, y]
            if a < 16:
                continue
            total += 0.299 * r + 0.587 * g + 0.114 * b
            weight += 1
    return weight > 0 and total / weight / 255 > 0.78


def logo_background_color(logo: Image.Image) -> tuple[int, int, int] | None:
    """Return a logo's uniform opaque border background color, if it has one."""
    rgba = logo.convert("RGBA")
    alpha = rgba.getchannel("A")
    alpha_bbox = alpha.point(lambda value: 255 if value >= 16 else 0).getbbox()
    if alpha_bbox:
        rgba = rgba.crop(alpha_bbox)
    width, height = rgba.size
    if width < 2 or height < 2:
        return None
    px = rgba.load()
    border = (
        [px[x, 0] for x in range(width)]
        + [px[x, height - 1] for x in range(width)]
        + [px[0, y] for y in range(height)]
        + [px[width - 1, y] for y in range(height)]
    )
    visible = [pixel[:3] for pixel in border if pixel[3] >= 16]
    if len(visible) < len(border) * BACKGROUND_BORDER_MIN_VISIBLE:
        return None
    buckets = Counter((r // 16, g // 16, b // 16) for r, g, b in visible)
    bucket, _count = buckets.most_common(1)[0]
    center = tuple(channel * 16 + 8 for channel in bucket)
    matching = [
        rgb
        for rgb in visible
        if sum(abs(a - b) for a, b in zip(rgb, center, strict=True)) <= BACKGROUND_TOLERANCE
    ]
    if len(matching) < len(visible) * BACKGROUND_BORDER_MIN_SHARE:
        return None
    color = tuple(round(sum(rgb[i] for rgb in matching) / len(matching)) for i in range(3))
    if min(color) >= 240:
        # A solid white mark is a logo on a tile, not a white card around a mark.
        rgb = rgba.convert("RGB")
        diff = ImageChops.difference(rgb, Image.new("RGB", rgba.size, color)).convert("L")
        hist = diff.histogram()
        colored = sum(hist[WHITE_BG_THRESHOLD + 1 :])
        if colored < width * height * 0.01:
            return None
    return color


def _fit_logo(logo: Image.Image, max_width: int, max_height: int | None = None) -> Image.Image:
    if max_height is None:
        max_height = max_width
    scale = min(max_width / logo.width, max_height / logo.height)
    size = (max(1, round(logo.width * scale)), max(1, round(logo.height * scale)))
    return logo.resize(size, Image.Resampling.LANCZOS)


def _logo_content_bbox(
    logo: Image.Image, background: tuple[int, int, int] | None
) -> tuple[int, int, int, int] | None:
    """Return the bounding box of the visible mark, excluding padding and card background."""
    rgba = logo.convert("RGBA")
    alpha = rgba.getchannel("A")
    alpha_bbox = alpha.point(lambda value: 255 if value >= 16 else 0).getbbox()
    if background is None:
        return alpha_bbox
    rgb = rgba.convert("RGB")
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, background)).convert("L")
    bbox = diff.point(lambda value: 255 if value > BACKGROUND_TOLERANCE else 0).getbbox()
    return bbox or alpha_bbox


def logo_tile_color(palette: Palette) -> tuple[int, int, int]:
    """Return the brand tile color behind a light logo."""
    primary = palette["primary"]
    return primary if _luma(primary) < 0.5 else palette["duotone_dark"]


def light_logo_preview(
    logo: Image.Image, color: tuple[int, int, int], size: int = 720
) -> Image.Image:
    """Composite a light logo on a solid brand-color tile so it stays visible on white."""
    img = Image.new("RGB", (size, size), color)
    fitted = _fit_logo(logo.convert("RGBA"), int(size * 0.82))
    img.paste(fitted, ((size - fitted.width) // 2, (size - fitted.height) // 2), fitted)
    return img


def _draw_band(draw, primary, accent, author, main, wordmark, band_h):
    """Bottom band: city label + board name + wordmark, naming this specific feed."""
    fg = _contrast(primary)
    top = SIZE - band_h
    draw.rectangle([0, top, SIZE, SIZE], fill=primary)
    draw.rectangle([0, top, SIZE, top + 10], fill=accent)  # accent hairline
    y = top + 40
    draw.text((MARGIN, y), (author or "").upper(), font=_font(False, 44), fill=fg)
    y += 64
    if main:
        for size in (84, 72, 60, 50):
            f = _font(True, size)
            lines = _wrap(draw, main, f, SIZE - 2 * MARGIN)
            if len(lines) * int(size * 1.1) <= band_h - 150:
                break
        for line in lines:
            draw.text((MARGIN, y), line, font=f, fill=fg)
            y += int(size * 1.1)
    if wordmark:
        draw.text((MARGIN, SIZE - 64), wordmark, font=_font(True, 38), fill=fg)


def _save(img: Image.Image, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    img.save(dest, "JPEG", quality=88)


def _drop_white_background(logo: Image.Image) -> Image.Image:
    """Make an opaque logo's near-white border background transparent."""
    rgba = logo.convert("RGBA")
    alpha = rgba.getchannel("A")
    alpha_bbox = alpha.point(lambda value: 255 if value >= 16 else 0).getbbox()
    if alpha_bbox:
        rgba = rgba.crop(alpha_bbox)
        alpha = rgba.getchannel("A")
    rgb = rgba.convert("RGB")
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, (255, 255, 255))).convert("L")
    colored = sum(diff.histogram()[WHITE_BG_THRESHOLD + 1 :])
    if colored < rgba.width * rgba.height * 0.01:
        return rgba
    white = diff.point(lambda value: 255 if value <= WHITE_BG_THRESHOLD else 0)
    width, height = white.size
    border = (
        [(x, 0) for x in range(width)]
        + [(x, height - 1) for x in range(width)]
        + [(0, y) for y in range(height)]
        + [(width - 1, y) for y in range(height)]
    )
    white_border = sum(1 for point in border if white.getpixel(point) == 255)
    if white_border < len(border) * WHITE_BORDER_MIN_FRACTION:
        return rgba
    background = white.copy()
    for point in border:
        if background.getpixel(point) == 255:
            ImageDraw.floodfill(background, point, 128, thresh=0)
    keep = background.point(lambda value: 0 if value == 128 else 255)
    rgba.putalpha(ImageChops.multiply(alpha, keep))
    return rgba


def two_tone_logo(
    logo: Image.Image,
    dark: tuple[int, int, int],
    light: tuple[int, int, int],
) -> Image.Image:
    """Recolor a logo into a two-color mark with the two city palette colors.

    Each visible pixel maps to the nearest city color, preserving the logo shape and
    transparency. An opaque near-white border background becomes transparent.
    """
    clean = _drop_white_background(logo)
    alpha = clean.getchannel("A")
    palette_img = Image.new("P", (1, 1))
    palette_img.putpalette(list(dark) + list(light) + list(light) * 254)
    mapped = (
        clean.convert("RGB").quantize(palette=palette_img, dither=Image.Dither.NONE).convert("RGB")
    )
    mapped.putalpha(alpha)
    return mapped


def render_logo_cover(
    logo_file: Path,
    dest: Path,
    *,
    author: str,
    feed_title: str,
    wordmark: str = "",
    body: str = "",
    colors: Sequence[str] = (),
    palette: Palette | None = None,
    duotone: bool = False,
) -> None:
    """Render a cover from a logo image and feed text (shared by covers and previews)."""
    raw_logo = Image.open(logo_file).convert("RGBA")
    if palette is None:
        palette = logo_palette(raw_logo, colors, seed=author or feed_title)
    logo = raw_logo
    if duotone:
        logo = two_tone_logo(raw_logo, palette["duotone_dark"], palette["duotone_light"])
    background = logo_background_color(logo)
    img = Image.new("RGB", (SIZE, SIZE), background or (255, 255, 255))
    light = background is None and is_light_logo(logo)
    band_h = 430
    region = SIZE - band_h
    box = int(region * 0.74)
    content_bbox = _logo_content_bbox(logo, background)
    content = logo.crop(content_bbox) if content_bbox else logo
    wide = content.width >= content.height * WIDE_LOGO_ASPECT
    draw = ImageDraw.Draw(img)
    if light:
        if duotone:
            tile_color = palette["duotone_dark"]
        else:
            tile_color = logo_tile_color(palette)
        if wide:
            tile_w = SIZE - 2 * MARGIN
            logo = _fit_logo(content, tile_w - 2 * WIDE_LOGO_PADDING, box)
            tile_h = logo.height + 2 * WIDE_LOGO_PADDING
            x0 = (SIZE - tile_w) // 2
            y0 = (region - tile_h) // 2
            draw.rounded_rectangle([x0, y0, x0 + tile_w, y0 + tile_h], radius=48, fill=tile_color)
        else:
            tile = min(box + 140, region - 60)
            x0 = (SIZE - tile) // 2
            y0 = (region - tile) // 2
            draw.rounded_rectangle([x0, y0, x0 + tile, y0 + tile], radius=48, fill=tile_color)
            logo = _fit_logo(logo, int(tile * 0.72))
    elif wide:
        logo = _fit_logo(content, SIZE - 2 * MARGIN, box)
    else:
        logo = _fit_logo(logo, box)
    img.paste(logo, ((SIZE - logo.width) // 2, (region - logo.height) // 2), logo)
    main = banner_title(author, feed_title, body)
    band_primary = palette["duotone_dark"] if duotone else palette["primary"]
    band_accent = palette["duotone_light"] if duotone else palette["accent"]
    _draw_band(draw, band_primary, band_accent, author, main, wordmark, band_h)
    _save(img, dest)


def _render_typographic(city, dest, wordmark):
    primary, accent = _resolve_colors(city)
    fg = _contrast(primary)
    img = Image.new("RGB", (SIZE, SIZE), primary)
    draw = ImageDraw.Draw(img)
    band_h = 150
    draw.rectangle([0, SIZE - band_h, SIZE, SIZE], fill=accent)
    draw.text((MARGIN, MARGIN), (city.podcast_author or "").upper(), font=_font(False, 50), fill=fg)
    main = banner_title(
        city.podcast_author or "", city.podcast_title or "", city.source.get("body") or ""
    )
    for size in (150, 130, 110, 92, 78):
        title_font = _font(True, size)
        lines = _wrap(draw, main, title_font, SIZE - 2 * MARGIN)
        line_h = int(size * 1.12)
        if len(lines) * line_h <= SIZE - band_h - MARGIN - 230:
            break
    y = MARGIN + 110
    for line in lines:
        draw.text((MARGIN, y), line, font=title_font, fill=fg)
        y += line_h
    if wordmark:
        wm_y = SIZE - band_h + (band_h - 46) // 2 - 6
        draw.text((MARGIN, wm_y), wordmark, font=_font(True, 46), fill=_contrast(accent))
    _save(img, dest)


def render_cover(
    city: City, dest: Path, wordmark: str = "", *, duotone: bool | None = None
) -> None:
    from citypods.city_logos import resolve_logo_record

    logo_file, record = resolve_logo_record(city)
    if logo_file is None:
        _render_typographic(city, dest, wordmark)
        return
    author = city.podcast_author or ""
    if record is None:
        palette = palette_from_colors(city.colors, author or city.slug)
        use_duotone = bool(duotone) if duotone is not None else False
    else:
        palette = None  # approved logos use detected banner colors and city duotone colors
        use_duotone = bool(record.get("duotone", False)) if duotone is None else duotone
    render_logo_cover(
        logo_file,
        dest,
        author=author,
        feed_title=city.podcast_title or "",
        wordmark=wordmark,
        body=city.source.get("body") or "",
        colors=city.colors or (),
        palette=palette,
        duotone=use_duotone,
    )


def dominant_colors(image: Image.Image, n: int = 2) -> list[str]:
    """Extract up to ``n`` representative brand hex colors (skip near-white/black/gray)."""
    im = image.convert("RGBA")
    bg = Image.new("RGBA", im.size, (255, 255, 255, 255))
    im = Image.alpha_composite(bg, im).convert("RGB").resize((120, 120))
    quant = im.quantize(colors=12).convert("RGB")
    picked: list[tuple[int, int, int]] = []
    for _count, (r, g, b) in sorted(quant.getcolors(120 * 120) or [], reverse=True):
        total, spread = r + g + b, max(r, g, b) - min(r, g, b)
        if total > 710 or total < 70 or spread < 28:  # skip white/black/gray
            continue
        # Require the next color to be visibly different from those already chosen.
        if any(abs(r - pr) + abs(g - pg) + abs(b - pb) < 120 for pr, pg, pb in picked):
            continue
        picked.append((r, g, b))
        if len(picked) >= n:
            break
    return [f"#{r:02x}{g:02x}{b:02x}" for r, g, b in picked]
