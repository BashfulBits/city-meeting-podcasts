"""Square chapter art from a stored slide (review/62 §13.5, step (d)).

A stored slide is a 16:9 JPEG (``slides.py``). Podcast apps want square, opaque art, so each slide
is fitted to the full width of a square canvas and the space above and below it is filled so the
slide looks like it continues:

1. **Solid fill.** Sample the slide's top and bottom edge rows. An edge colour is used only when it
   is really the slide's *background*: the edge row is one colour, and that colour also fills a
   real share of the slide away from the edge. A thin strip of another colour along the top or
   bottom (a header bar, a footer rule) is not a background, so the slide's main background colour
   is used instead when it has one.
2. **Edge wash.** A logo, swoosh or caption touching an edge does not stop the main background
   from continuing, unless bars run down both sides of the slide. Everything else (photos,
   gradients, split designs, video frames) gets bands made from the rows next to them: each edge
   strip is stretched out and blurred, then fades toward the slide's overall colour away from the
   slide, so a loud footer is not stretched into a stripe.

Everything here is pure Pillow, with no numpy, and works on a 160 px thumbnail for the analysis.
"""

from __future__ import annotations

import io
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

ART_SIZE = 1400
ART_RECIPE = "square-edge-fill-v2"
JPEG_QUALITY = 85
MAX_BYTES = 350_000

_THUMB_WIDTH = 160
# RGB distance (Euclidean) within which two pixels count as the same colour.
_EDGE_TOLERANCE = 14  # one edge row must be this uniform
_BACKGROUND_TOLERANCE = 26  # and its colour may drift this far across the slide
_EDGE_PX = 3  # full-resolution rows sampled at each edge
_EDGE_UNIFORM_SHARE = 0.90  # share of the edge pixels that must match the edge colour
_STRIP_SHARE = 0.12  # rows this close to an edge are a strip, not the background
_BACKGROUND_SHARE = 0.20  # share of the rest of the slide that must match the edge colour
_DOMINANT_SHARE = 0.40  # a main background must cover at least this much of the slide
_DECORATED_SHARE = 0.80  # an edge this much main background may carry a logo or swoosh
_BLUR_RADIUS = 36
_WASH_STRIP = 0.05  # share of the slide's height used for each band's colour
_WASH_RADIUS = 40
_WASH_FADE = 0.65
_BLUR_BRIGHTNESS = 0.72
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

    mode: str  # "solid" or "blur"
    top: RGB | None = None
    bottom: RGB | None = None
    reason: str = ""


def _pixels(image: Image.Image) -> list[RGB]:
    getter = getattr(image, "get_flattened_data", None) or image.getdata
    return list(getter())


def _dist(a: RGB, b: RGB) -> float:
    return ((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2) ** 0.5


def _median(pixels: list[RGB]) -> RGB:
    return (
        sorted(p[0] for p in pixels)[len(pixels) // 2],
        sorted(p[1] for p in pixels)[len(pixels) // 2],
        sorted(p[2] for p in pixels)[len(pixels) // 2],
    )


def _mean(pixels: list[RGB]) -> RGB:
    n = len(pixels) or 1
    return (
        round(sum(p[0] for p in pixels) / n),
        round(sum(p[1] for p in pixels) / n),
        round(sum(p[2] for p in pixels) / n),
    )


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


_INSET_PX = 3  # the outermost rows blend with the capture border; analysis starts inside them


def _core(image: Image.Image) -> Image.Image:
    inset = min(_INSET_PX, image.height // 8, image.width // 8)
    return image.crop((inset, inset, image.width - inset, image.height - inset)).convert("RGB")


def _edge_pixels(core: Image.Image, *, top: bool) -> list[RGB]:
    """The outermost full-resolution rows of one edge, so the rows beside it do not blend in."""
    rows = min(_EDGE_PX, core.height)
    box = (0, 0, core.width, rows) if top else (0, core.height - rows, core.width, core.height)
    return _pixels(core.crop(box))[::2]


def _thumb(image: Image.Image) -> tuple[list[list[RGB]], int, int]:
    height = max(8, round(_THUMB_WIDTH * image.height / image.width))
    small = image.convert("RGB").resize((_THUMB_WIDTH, height), Image.Resampling.BOX)
    flat = _pixels(small)
    rows = [flat[y * _THUMB_WIDTH : (y + 1) * _THUMB_WIDTH] for y in range(height)]
    return rows, _THUMB_WIDTH, height


def _dominant(rows: list[list[RGB]]) -> tuple[RGB, float]:
    """The slide's main colour (mean shift from the busiest 16-level bin) and its pixel share."""
    flat = [p for row in rows for p in row]
    bins = Counter((p[0] >> 4, p[1] >> 4, p[2] >> 4) for p in flat)
    (r, g, b), _ = bins.most_common(1)[0]
    centre: RGB = (r * 16 + 8, g * 16 + 8, b * 16 + 8)
    for _ in range(4):
        near = [p for p in flat if _dist(p, centre) <= _BACKGROUND_TOLERANCE]
        if not near:
            break
        centre = _mean(near)
    share = sum(1 for p in flat if _dist(p, centre) <= _BACKGROUND_TOLERANCE) / len(flat)
    return centre, share


def _edge(rows: list[list[RGB]], pixels: list[RGB], *, top: bool) -> tuple[RGB | None, str]:
    """The colour of one edge when it is a uniform background colour, else why it is not."""
    height = len(rows)
    colour = _median(pixels)
    uniform = sum(1 for p in pixels if _dist(p, colour) <= _EDGE_TOLERANCE) / len(pixels)
    if uniform < _EDGE_UNIFORM_SHARE:
        return None, f"{'top' if top else 'bottom'} edge is not one colour ({uniform:.0%})"
    strip = max(2, round(height * _STRIP_SHARE))
    rest = rows[strip:] if top else rows[: height - strip]
    rest_pixels = [p for row in rest for p in row]
    share = sum(1 for p in rest_pixels if _dist(p, colour) <= _BACKGROUND_TOLERANCE) / max(
        1, len(rest_pixels)
    )
    if share < _BACKGROUND_SHARE:
        return None, (
            f"{'top' if top else 'bottom'} edge colour is only a strip "
            f"({share:.0%} of the slide beyond it)"
        )
    return colour, ""


def _side_bars(row: list[RGB], colour: RGB) -> bool:
    """Whether both ends of an edge row are another colour: bars down the sides of the slide.

    Bars are part of the picture's frame, so a flat band that ends against them looks wrong.
    """
    k = max(2, len(row) * 6 // 100)
    ends = (row[:k], row[-k:])
    return all(
        sum(1 for p in end if _dist(p, colour) > _EDGE_TOLERANCE) / len(end) >= 0.8 for end in ends
    )


def plan_fill(image: Image.Image) -> FillPlan:
    """Decide the fill for the bands above and below a slide."""
    core = _core(image)
    rows, _, _ = _thumb(core)
    dominant, dominant_share = _dominant(rows)
    sides: list[RGB | None] = []
    reasons: list[str] = []
    for top in (True, False):
        pixels = _edge_pixels(core, top=top)
        colour, why = _edge(rows, pixels, top=top)
        if colour is None and "not one colour" in why and dominant_share >= _DOMINANT_SHARE:
            # A logo, a swoosh or a caption touches this edge, but most of it is the slide's main
            # background: continue that, and let the decoration end at the slide's edge.
            edge_colour = _median(pixels)
            matching = sum(1 for p in pixels if _dist(p, edge_colour) <= _EDGE_TOLERANCE)
            if (
                matching / len(pixels) >= _DECORATED_SHARE
                and _dist(edge_colour, dominant) <= _BACKGROUND_TOLERANCE
                and not _side_bars(pixels[: core.width // 2], edge_colour)
            ):
                colour, why = dominant, why + "; decorated edge, used the main background"
        if colour is None and "only a strip" in why and dominant_share >= _DOMINANT_SHARE:
            # A header bar or footer rule: continue the slide's main background instead of
            # stretching the strip into a huge band.
            colour, why = dominant, why + "; used the main background"
        sides.append(colour)
        if why:
            reasons.append(why)
    if sides[0] is not None and sides[1] is not None:
        return FillPlan("solid", sides[0], sides[1], "; ".join(reasons))
    return FillPlan("blur", reason="; ".join(reasons) or "no clean background")


def _fit(image: Image.Image) -> Image.Image:
    scale = min(ART_SIZE / image.width, ART_SIZE / image.height)
    size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
    return image.resize(size, Image.Resampling.LANCZOS)


def _blurred_cover(image: Image.Image) -> Image.Image:
    scale = max(ART_SIZE / image.width, ART_SIZE / image.height)
    big = image.resize(
        (round(image.width * scale), round(image.height * scale)), Image.Resampling.BILINEAR
    )
    left, top = (big.width - ART_SIZE) // 2, (big.height - ART_SIZE) // 2
    cover = big.crop((left, top, left + ART_SIZE, top + ART_SIZE))
    cover = cover.filter(ImageFilter.GaussianBlur(_BLUR_RADIUS))
    return ImageEnhance.Brightness(cover).enhance(_BLUR_BRIGHTNESS)


def _edge_wash(fitted: Image.Image, y: int) -> Image.Image:
    """Bands made from the rows next to them: each edge strip stretched out and blurred.

    The colour next to the slide continues into the band (a coloured footer, a logo's tint) and
    nothing from the far side of the slide, or its text, shows through.
    """
    canvas = Image.new("RGB", (ART_SIZE, ART_SIZE))
    strip = max(8, round(fitted.height * _WASH_STRIP))
    top_h, bottom_h = y, ART_SIZE - y - fitted.height
    canvas.paste(fitted.crop((0, 0, fitted.width, strip)).resize((ART_SIZE, top_h)), (0, 0))
    canvas.paste(
        fitted.crop((0, fitted.height - strip, fitted.width, fitted.height)).resize(
            (ART_SIZE, bottom_h)
        ),
        (0, y + fitted.height),
    )
    canvas.paste(fitted, (0, y))
    washed = canvas.filter(ImageFilter.GaussianBlur(_WASH_RADIUS))
    # Far from the slide the band fades toward the slide's overall colour, so a loud footer is not
    # stretched into a hundreds-of-pixels stripe.
    average = fitted.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    flat = Image.new("RGB", (ART_SIZE, ART_SIZE), average)
    mask = Image.new("L", (ART_SIZE, ART_SIZE), 0)
    draw = ImageDraw.Draw(mask)
    for row in range(top_h):
        draw.line((0, row, ART_SIZE, row), fill=round(255 * _WASH_FADE * (1 - row / top_h)))
    for row in range(bottom_h):
        yy = ART_SIZE - 1 - row
        draw.line((0, yy, ART_SIZE, yy), fill=round(255 * _WASH_FADE * (1 - row / bottom_h)))
    return Image.composite(flat, washed, mask)


def render_square(image: Image.Image) -> tuple[Image.Image, FillPlan]:
    """The slide on an opaque ``ART_SIZE`` square, and the fill that was chosen."""
    slide = trim_bars(trim_borders(image.convert("RGB")))
    plan = plan_fill(slide)
    fitted = _fit(slide)
    x, y = (ART_SIZE - fitted.width) // 2, (ART_SIZE - fitted.height) // 2
    sides_full = fitted.width >= ART_SIZE
    if plan.mode == "solid" and plan.top and plan.bottom and sides_full:
        canvas = Image.new("RGB", (ART_SIZE, ART_SIZE), plan.top)
        below = Image.new("RGB", (ART_SIZE, ART_SIZE - y - fitted.height), plan.bottom)
        canvas.paste(below, (0, y + fitted.height))
    else:
        if plan.mode == "solid":
            plan = FillPlan("blur", reason=plan.reason + "; slide does not span the width")
        canvas = _edge_wash(fitted, y) if sides_full else _blurred_cover(slide)
    canvas.paste(fitted, (x, y))
    return canvas, plan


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
ART_TAG = "sq2"  # in the object name; bump with ART_RECIPE so old art is not reused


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
