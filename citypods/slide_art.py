"""Square chapter art from a stored slide (review/62 §13.5, step (d)).

A stored slide is a 16:9 JPEG (``slides.py``). Podcast apps want square, opaque art, so each slide
is fitted to the full width of a square canvas over the slide's most common solid neutral colour
(close to grey), with a soft drop shadow behind it so the slide sits like a raised card above and
below the background.

Everything here is pure Pillow, with no numpy, and works on a 160 px thumbnail for the analysis.
"""

from __future__ import annotations

import io
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

ART_SIZE = 1400
ART_RECIPE = "square-neutral-shadow-v1"
JPEG_QUALITY = 85
MAX_BYTES = 350_000

_THUMB_WIDTH = 160
_NEUTRAL_CHROMA_MAX = 22
_NEUTRAL_BUCKET = 8
_NEUTRAL_DEFAULT: RGB = (224, 226, 230)
_NEUTRAL_DARK_FLOOR = 45
_NEUTRAL_DARK_FALLBACK: RGB = (56, 58, 64)
_NEUTRAL_LIGHT_CAP = 245
_DROP_SHADOW_ALPHA = 72
_DROP_SHADOW_BLUR = 22
_TOP_SHADOW_ALPHA = 32
_TOP_SHADOW_BLUR = 10
_BAR_LUMA = 16
_BORDER_MAX_PX = 20  # capture junk along an edge is never deeper than this
_JUNK_LUMA = 24
_SETTLE = 14  # a row has settled when the rows after it are within this colour distance
_LOOKAHEAD = (
    1,
    2,
    3,
    4,
    6,
    8,
    11,
    14,
)  # past a run of identical junk rows, a thick bar is not junk
_BAR_SYMMETRY = 0.012
_COMMON_ASPECTS = (1.0, 1.25, 1.3333, 1.5, 1.6, 1.7778, 1.85, 2.0, 2.3333, 2.39)

RGB = tuple[int, int, int]


@dataclass(frozen=True)
class FillPlan:
    """How the bands above and below the slide are filled, and why."""

    mode: str  # "neutral"
    top: RGB | None = None
    bottom: RGB | None = None
    reason: str = ""


def _pixels(image: Image.Image) -> list[RGB]:
    getter = getattr(image, "get_flattened_data", None) or image.getdata
    return list(getter())


def _dist(a: RGB, b: RGB) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def _is_junk(colour: RGB) -> bool:
    """Near black, or the saturated green a failed decode leaves: what capture junk looks like."""
    r, g, b = colour
    return max(colour) <= _JUNK_LUMA or (g > r + 60 and g > b + 60)


def _edge_cut(means: list[RGB]) -> int:
    """How many rows (or columns) to drop from one edge, given their mean colours edge-inward.

    Video capture leaves a few junk rows along an edge: a green line, near-black rows, then a fade
    up into the picture. An edge that does not start with such a row is the slide itself. The
    picture starts at the first row that agrees with the rows after it, and one more row goes with
    the junk since it blends in. A dark slide settles at once and loses nothing.
    """
    if not means or not _is_junk(means[0]):
        return 0
    limit = min(_BORDER_MAX_PX, len(means) - _LOOKAHEAD[-1] - 1)
    cut = 0
    while cut < limit and any(_dist(means[cut], means[cut + k]) > _SETTLE for k in _LOOKAHEAD):
        cut += 1
    return cut + 1 if cut else 0


def trim_borders(image: Image.Image) -> Image.Image:
    """Crop the near-black rows and columns, and the fade after them, that capture leaves."""
    image = image.convert("RGB")
    width, height = image.size
    rows = _pixels(image.resize((1, height), Image.Resampling.BOX))
    cols = _pixels(image.resize((width, 1), Image.Resampling.BOX))
    top, bottom = _edge_cut(rows), _edge_cut(rows[::-1])
    left, right = _edge_cut(cols), _edge_cut(cols[::-1])
    if not (left or top or right or bottom):
        return image
    return image.crop((left, top, width - right, height - bottom))


def trim_bars(image: Image.Image) -> Image.Image:
    """Crop pure-black letterbox or pillarbox bars that padding added, never dark slide content.

    Only symmetric bars are cropped, and only when what is left has a common screen aspect ratio,
    so a dark slide with a little centred text is left whole.
    """
    gray = image.convert("L")
    mask = gray.point(lambda v: 255 if v > _BAR_LUMA else 0)
    box = mask.getbbox()
    width, height = image.size
    if not box:
        return image
    left, top, right, bottom = box
    right, bottom = width - right, height - bottom
    if max(left, top, right, bottom) < 0.015 * max(width, height):
        return image
    sym_x = abs(left - right) <= _BAR_SYMMETRY * width
    sym_y = abs(top - bottom) <= _BAR_SYMMETRY * height
    if (left or right) and (top or bottom):
        return image
    if not ((left or right) and sym_x or (top or bottom) and sym_y):
        return image
    cropped = image.crop(box)
    aspect = cropped.width / cropped.height
    if not any(abs(aspect - a) / a < 0.02 for a in _COMMON_ASPECTS):
        return image
    return cropped


def neutral_background(image: Image.Image) -> tuple[RGB, str]:
    """Most common low-saturation neutral colour in the slide, quantized to 8-step buckets."""
    height = max(1, round(_THUMB_WIDTH * image.height / image.width))
    thumb = image.convert("RGB").resize((_THUMB_WIDTH, height), Image.Resampling.BILINEAR)
    counts: Counter[RGB] = Counter()
    half = _NEUTRAL_BUCKET // 2
    for r, g, b in _pixels(thumb):
        if max(r, g, b) - min(r, g, b) <= _NEUTRAL_CHROMA_MAX:
            q = (
                r // _NEUTRAL_BUCKET * _NEUTRAL_BUCKET + half,
                g // _NEUTRAL_BUCKET * _NEUTRAL_BUCKET + half,
                b // _NEUTRAL_BUCKET * _NEUTRAL_BUCKET + half,
            )
            counts[q] += 1
    if not counts:
        return _NEUTRAL_DEFAULT, "no neutral pixels; default grey"
    top_colour, _ = counts.most_common(1)[0]
    luma = 0.2126 * top_colour[0] + 0.7152 * top_colour[1] + 0.0722 * top_colour[2]
    if luma < _NEUTRAL_DARK_FLOOR:
        return _NEUTRAL_DARK_FALLBACK, "near-black slide; lifted dark grey for shadow contrast"
    capped: RGB = (
        min(_NEUTRAL_LIGHT_CAP, top_colour[0]),
        min(_NEUTRAL_LIGHT_CAP, top_colour[1]),
        min(_NEUTRAL_LIGHT_CAP, top_colour[2]),
    )
    return capped, "dominant neutral colour"


def plan_fill(image: Image.Image) -> FillPlan:
    """Decide the neutral background colour for the bands above and below a slide."""
    bg, reason = neutral_background(image)
    return FillPlan("neutral", bg, bg, reason)


def _fit(image: Image.Image) -> Image.Image:
    scale = min(ART_SIZE / image.width, ART_SIZE / image.height)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    return image.resize(size, Image.Resampling.LANCZOS)


def _apply_drop_shadow(canvas: Image.Image, x: int, y: int, width: int, height: int) -> Image.Image:
    """Composite a subtle downward drop shadow and top ambient shadow behind the slide card."""
    pad = 40 if width >= ART_SIZE else 0
    drop = Image.new("RGBA", (ART_SIZE, ART_SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(drop).rectangle(
        (x - pad, y + 6, x + width + pad, y + height + 8),
        fill=(0, 0, 0, _DROP_SHADOW_ALPHA),
    )
    canvas = Image.alpha_composite(canvas, drop.filter(ImageFilter.GaussianBlur(_DROP_SHADOW_BLUR)))

    top = Image.new("RGBA", (ART_SIZE, ART_SIZE), (0, 0, 0, 0))
    ImageDraw.Draw(top).rectangle(
        (x - pad, y - 2, x + width + pad, y + height),
        fill=(0, 0, 0, _TOP_SHADOW_ALPHA),
    )
    return Image.alpha_composite(canvas, top.filter(ImageFilter.GaussianBlur(_TOP_SHADOW_BLUR)))


def render_square(image: Image.Image) -> tuple[Image.Image, FillPlan]:
    """The slide on an opaque ``ART_SIZE`` square, and the fill that was chosen."""
    slide = trim_bars(trim_borders(image.convert("RGB")))
    plan = plan_fill(slide)
    bg = plan.top or _NEUTRAL_DEFAULT
    fitted = _fit(slide)
    x, y = (ART_SIZE - fitted.width) // 2, (ART_SIZE - fitted.height) // 2
    canvas = Image.new("RGBA", (ART_SIZE, ART_SIZE), (*bg, 255))
    canvas = _apply_drop_shadow(canvas, x, y, fitted.width, fitted.height)
    canvas.paste(fitted, (x, y))
    return canvas.convert("RGB"), plan


def encode_square(image: Image.Image, *, max_bytes: int = MAX_BYTES) -> bytes:
    """Progressive JPEG, lowering quality only when the slide is too detailed for ``max_bytes``."""
    quality = JPEG_QUALITY
    while True:
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=quality, optimize=True, progressive=True)
        data = buffer.getvalue()
        if len(data) <= max_bytes or quality <= 60:
            return data
        quality -= 5


def square_art(data: bytes) -> tuple[bytes, FillPlan]:
    """Stored slide JPEG bytes in, square JPEG bytes out (plus the fill decision)."""
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        canvas, plan = render_square(image)
    return encode_square(canvas), plan


# ---------------------------------------------------------------------------------------------
# Which slides get art, and where it is stored
# ---------------------------------------------------------------------------------------------

MIN_SLIDE_SECONDS = 10.0  # a slide on screen for less than this is not worth a chapter image
ART_TAG = "sq3"  # in the object name; bump with ART_RECIPE so old art is not reused


@dataclass(frozen=True)
class SlideRef:
    """One slide that gets square art: its served-clock window and where its art lives.

    The art's identity comes from the stored slide's content address and the recipe, so it is known
    without fetching or drawing anything.
    """

    start: float
    end: float
    source_key: str
    art_key: str
    art_url: str
    digest: str


def square_key(slide_key: str) -> str:
    """Storage key of the square art made from the stored slide at ``slide_key``."""
    directory, _, name = slide_key.rpartition("/")
    return f"{directory}/{ART_TAG}-{name}" if directory else f"{ART_TAG}-{name}"


def slide_refs(episode: object) -> list[SlideRef]:
    """The episode's slides that get art, in served time.

    Slides on screen for under ``MIN_SLIDE_SECONDS`` are skipped, and a slide that follows
    itself (the same stored image twice in a row) is dropped.
    """
    from citypods.slides import episode_served_slides, ready_slide_items

    items = {str(i["url"]): i for i in ready_slide_items(episode)}  # type: ignore[arg-type]
    refs: list[SlideRef] = []
    previous = ""
    for row in episode_served_slides(episode):  # type: ignore[arg-type]
        url = str(row["url"])
        start, end = float(row["start"]), float(row["end"])
        item = items.get(url)
        if item is None or not isinstance(item.get("key"), str):
            continue
        if end - start < MIN_SLIDE_SECONDS or url == previous:
            continue
        previous = url
        key = square_key(item["key"])
        directory, _, name = url.rpartition("/")
        refs.append(
            SlideRef(
                start,
                end,
                item["key"],
                key,
                f"{directory}/{ART_TAG}-{name}",
                f"{ART_RECIPE}:{item['key'].rpartition('/')[2]}",
            )
        )
    return refs


def load_art(storage: object, ref: SlideRef, workdir: Path) -> bytes | None:
    """Square art bytes for ``ref``: the stored object when it exists, else drawn from the stored
    slide and stored under its content-addressed key. ``None`` when the slide cannot be read or
    drawn, so one bad slide costs its own image and not the episode."""
    target = workdir / "art.jpg"
    try:
        if storage.exists(ref.art_key) and storage.get_file(ref.art_key, target):  # type: ignore[attr-defined]
            return target.read_bytes()
        source = workdir / "slide.jpg"
        if not storage.get_file(ref.source_key, source):  # type: ignore[attr-defined]
            return None
        data, _plan = square_art(source.read_bytes())
        target.write_bytes(data)
        storage.put_file(ref.art_key, target, "image/jpeg")  # type: ignore[attr-defined]
        return data
    except (OSError, ValueError):
        return None
