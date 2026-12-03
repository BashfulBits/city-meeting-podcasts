"""Square chapter art (review/62 §13.5 step (d)): edge fill, slide choice, renderer hook."""

from __future__ import annotations

import io
import random
from datetime import UTC, datetime

from PIL import Image, ImageDraw

from citypods import embedded_chapters as ec
from citypods import slide_art as sa
from citypods.id3_chapters import parse_tag
from citypods.storage.local import LocalStorage
from tests.test_embedded_chapters import (
    _episode,
    _finish,
    _materialize,
    _Runner,
    _storage,
)

WHITE = (250, 250, 248)


def _slide(background=WHITE, *, header=None, footer=None, size=(1280, 720)) -> Image.Image:
    image = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(image)
    if header:
        draw.rectangle((0, 0, size[0], int(size[1] * 0.07)), fill=header)
    if footer:
        draw.rectangle((0, int(size[1] * 0.94), size[0], size[1]), fill=footer)
    for row in range(8):  # some body text so the slide is not flat
        y = int(size[1] * 0.2) + row * 40
        draw.rectangle((120, y, 120 + 600 + row * 20, y + 12), fill=(30, 30, 30))
    return image


def _jpeg(image: Image.Image) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=88)
    return buffer.getvalue()


def _top_left(image: Image.Image) -> tuple[int, int, int]:
    return image.getpixel((4, 4))


def _bottom_left(image: Image.Image) -> tuple[int, int, int]:
    return image.getpixel((4, image.height - 5))


def _close(a, b, tol=14) -> bool:
    return sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5 <= tol


def test_output_is_an_opaque_square_jpeg():
    data, _plan = sa.square_art(_jpeg(_slide()))
    image = Image.open(io.BytesIO(data))
    assert image.format == "JPEG" and image.mode == "RGB"
    assert image.size == (sa.ART_SIZE, sa.ART_SIZE)
    assert len(data) <= sa.MAX_BYTES


def test_a_plain_background_continues_above_and_below():
    canvas, plan = sa.render_square(_slide())
    assert plan.mode == "solid"
    assert _close(_top_left(canvas), WHITE) and _close(_bottom_left(canvas), WHITE)


def test_a_dark_slide_continues_in_black():
    canvas, plan = sa.render_square(_slide((0, 0, 0)))
    assert plan.mode == "solid" and _top_left(canvas) == (0, 0, 0)


def test_thin_strips_do_not_set_the_fill_the_main_background_does():
    # A dark header bar and a coloured footer rule, on a white slide: the bands are white.
    slide = _slide(WHITE, header=(40, 60, 70), footer=(0, 170, 200))
    canvas, plan = sa.render_square(slide)
    assert plan.mode == "solid"
    assert "strip" in plan.reason
    assert _close(_top_left(canvas), WHITE) and _close(_bottom_left(canvas), WHITE)


def test_a_strip_with_no_main_background_falls_back_to_blur():
    # Header bar over a busy photograph-like body: nothing to continue.
    rng = random.Random(1)
    noise = Image.frombytes(
        "RGB", (320, 180), bytes(rng.randrange(256) for _ in range(320 * 180 * 3))
    )
    slide = noise.resize((1280, 720))
    ImageDraw.Draw(slide).rectangle((0, 0, 1280, 50), fill=(40, 60, 70))
    _canvas, plan = sa.render_square(slide)
    assert plan.mode == "blur"


def test_two_tone_slide_keeps_each_side_its_own_colour():
    slide = Image.new("RGB", (1280, 720), (20, 40, 90))
    ImageDraw.Draw(slide).rectangle((0, 360, 1280, 720), fill=(235, 235, 235))
    canvas, plan = sa.render_square(slide)
    assert plan.mode == "solid"
    assert _close(_top_left(canvas), (20, 40, 90)) and _close(_bottom_left(canvas), (235, 235, 235))


def test_a_logo_on_the_edge_does_not_stop_the_background():
    slide = _slide()
    ImageDraw.Draw(slide).rectangle((1150, 700, 1280, 720), fill=(180, 30, 40))  # swoosh, bottom
    canvas, plan = sa.render_square(slide)
    assert plan.mode == "solid" and _close(_bottom_left(canvas), WHITE)


def test_bars_down_both_sides_stop_a_flat_band():
    slide = _slide()
    draw = ImageDraw.Draw(slide)
    draw.rectangle((0, 0, 130, 720), fill=(0, 0, 0))  # uneven, so not cropped as a pillarbox
    draw.rectangle((1190, 0, 1280, 720), fill=(0, 0, 0))
    _canvas, plan = sa.render_square(slide)
    assert plan.mode == "blur"


def test_a_header_colour_continues_into_the_wash():
    # Not a clean background (a photo body), but the crimson header's colour should carry upward.
    rng = random.Random(3)
    body = Image.frombytes("RGB", (160, 90), bytes(rng.randrange(256) for _ in range(160 * 90 * 3)))
    slide = body.resize((1280, 720))
    ImageDraw.Draw(slide).rectangle((0, 0, 1280, 120), fill=(140, 0, 50))
    canvas, plan = sa.render_square(slide)
    assert plan.mode == "blur"
    red, green, blue = canvas.getpixel((700, 120))
    assert red > green + 60 and red > blue + 40  # crimson just above the slide


def test_a_photograph_sits_on_a_blurred_copy_of_itself():
    rng = random.Random(2)
    photo = Image.frombytes(
        "RGB", (160, 90), bytes(rng.randrange(256) for _ in range(160 * 90 * 3))
    )
    canvas, plan = sa.render_square(photo.resize((1280, 720)))
    assert plan.mode == "blur" and canvas.size == (sa.ART_SIZE, sa.ART_SIZE)


def test_capture_junk_rows_do_not_hide_the_background():
    # Green line, black rows and a fade along the top edge; black column down the left side.
    slide = _slide()
    draw = ImageDraw.Draw(slide)
    draw.rectangle((0, 0, 1280, 1), fill=(16, 159, 10))
    draw.rectangle((0, 2, 1280, 5), fill=(0, 0, 0))
    for i, shade in enumerate((40, 90, 150, 210)):
        draw.rectangle((0, 6 + i, 1280, 6 + i), fill=(shade, shade, shade))
    draw.rectangle((0, 0, 0, 720), fill=(0, 0, 0))
    canvas, plan = sa.render_square(slide)
    assert plan.mode == "solid" and _close(_top_left(canvas), WHITE)


def test_a_dark_slide_is_not_trimmed_as_a_border():
    slide = _slide((0, 0, 0))
    assert sa.trim_borders(slide).size == slide.size


def test_black_pillarbox_bars_are_cropped_when_the_rest_is_a_screen_shape():
    inner = _slide(WHITE, size=(960, 720))  # 4:3
    slide = Image.new("RGB", (1280, 720), (0, 0, 0))
    slide.paste(inner, (160, 0))
    assert sa.trim_bars(slide).size == (960, 720)
    canvas, plan = sa.render_square(slide)
    assert plan.mode == "solid" and _close(_top_left(canvas), WHITE)


# ---------------------------------------------------------------------------------------------
# Which slides get art
# ---------------------------------------------------------------------------------------------

BASE = "https://cdn.example"


def _with_slides(ep, spans):
    ep.slides = {
        "status": "ready",
        "items": [
            {
                "source_id": "s0",
                "source_start": start,
                "source_end": end,
                "key": f"slides/{ep.uid}/{name}.jpg",
                "url": f"{BASE}/slides/{ep.uid}/{name}.jpg",
            }
            for name, start, end in spans
        ],
    }
    return ep


def test_square_keys_sit_beside_the_stored_slide():
    assert sa.square_key("slides/ep-1/abc123.jpg") == f"slides/ep-1/{sa.ART_TAG}-abc123.jpg"


def test_short_and_repeated_slides_get_no_art():
    ep = _with_slides(
        _episode(),
        [("a", 0, 40), ("b", 40, 45), ("c", 45, 120), ("c", 120, 200), ("d", 200, 260)],
    )
    refs = sa.slide_refs(ep)
    assert [r.source_key.rpartition("/")[2] for r in refs] == ["a.jpg", "c.jpg", "d.jpg"]
    assert refs[0].art_url == f"{BASE}/slides/ep-1/{sa.ART_TAG}-a.jpg"
    assert refs[0].digest == f"{sa.ART_RECIPE}:a.jpg"


# ---------------------------------------------------------------------------------------------
# In the renderer
# ---------------------------------------------------------------------------------------------


def _store_slides(storage, ep):
    for item in ep.slides["items"]:
        path = storage._path(item["key"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(_jpeg(_slide()))


def _loader(storage):
    return lambda slide, workdir: sa.load_art(storage, slide.ref, workdir)


def test_chapters_carry_square_art_made_from_the_stored_slides(tmp_path):
    ep = _finish(_episode(published=datetime(2026, 8, 1, tzinfo=UTC)))
    _with_slides(ep, [("a", 0, 70), ("b", 70, 150), ("d", 200, 260)])
    storage: LocalStorage = _storage(tmp_path, ep)
    _store_slides(storage, ep)
    stats = _materialize(
        storage, [ep], _Runner(), art_for=ec.slide_art_refs, art_data=_loader(storage)
    )
    assert not stats.errors
    record = ep.embedded_audio
    tag = parse_tag(storage._path(record["key"]).read_bytes())
    assert tag.chapters[0]["image"] is not None
    image = Image.open(io.BytesIO(tag.chapters[0]["image"].data))
    assert image.size == (sa.ART_SIZE, sa.ART_SIZE)
    assert any(e.img and f"/{sa.ART_TAG}-a.jpg" in e.img for e in ec.served_plan(ep))
    # The art is stored once, under its content-addressed key.
    assert storage.exists(f"slides/{ep.uid}/{sa.ART_TAG}-a.jpg")


def test_new_slides_after_the_mp3_exists_make_the_episode_dirty_again(tmp_path):
    from citypods.stages import AudioStage, stage_is_dirty

    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    _materialize(storage, [ep], _Runner())
    assert not ec.episode_needs_embedded_audio(ep, ec.slide_art_refs)
    _with_slides(ep, [("a", 0, 70)])  # the slides lane finished later
    assert ec.episode_needs_embedded_audio(ep, ec.slide_art_refs)
    from tests.test_embedded_chapters import _city

    assert stage_is_dirty(AudioStage(), ep, _city(), embedded_chapters_enabled=True)


def test_a_slide_that_cannot_be_read_costs_only_its_own_image(tmp_path):
    ep = _finish(_episode())
    _with_slides(ep, [("a", 0, 70), ("b", 70, 150)])
    storage = _storage(tmp_path, ep)
    _store_slides(storage, ep)
    storage._path(ep.slides["items"][0]["key"]).unlink()  # slide a is gone
    stats = _materialize(
        storage, [ep], _Runner(), art_for=ec.slide_art_refs, art_data=_loader(storage)
    )
    assert not stats.errors and ep.embedded_audio["key"]
    plan = ec.served_plan(ep)
    assert plan[0].img is None  # slide a was the cover and is gone
    assert any(e.img and f"/{sa.ART_TAG}-b.jpg" in e.img for e in plan)


def test_a_repeated_slide_keeps_each_occurrence_in_the_plan(tmp_path):
    ep = _finish(_episode())
    _with_slides(ep, [("a", 0, 70), ("b", 70, 150), ("a", 150, 230)])
    storage = _storage(tmp_path, ep)
    _store_slides(storage, ep)
    _materialize(storage, [ep], _Runner(), art_for=ec.slide_art_refs, art_data=_loader(storage))
    plan = ec.served_plan(ep)
    assert [e.start_ms for e in plan if not e.toc] == [70_000, 150_000]


def test_an_unloadable_slide_does_not_reupload_an_unchanged_mp3(tmp_path):
    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    _materialize(storage, [ep], _Runner())  # an MP3 with no art yet
    first = dict(ep.embedded_audio)
    _with_slides(ep, [("a", 0, 70)])  # the slide's file never reached storage
    stats = _materialize(
        storage, [ep], _Runner(), art_for=ec.slide_art_refs, art_data=_loader(storage)
    )
    assert stats.errors and ep.embedded_audio["key"] == first["key"]
    assert ep.embedded_audio["failed"]["target"] != first["key"]
    again = _materialize(
        storage, [ep], _Runner(), art_for=ec.slide_art_refs, art_data=_loader(storage)
    )
    assert again.deferred == {"recent-failure": 1}


def test_art_of_the_embedded_plan_stays_referenced(tmp_path):
    import json

    from citypods.records import referenced_audio_keys

    ep = _finish(_episode())
    _with_slides(ep, [("a", 0, 70)])
    storage = _storage(tmp_path, ep)
    _store_slides(storage, ep)
    _materialize(storage, [ep], _Runner(), art_for=ec.slide_art_refs, art_data=_loader(storage))
    source = tmp_path / "state" / "sources" / "s"
    source.mkdir(parents=True)
    record = {"audio": {"embedded": ep.embedded_audio}, "slides": {}}  # slides since replaced
    (source / "episodes.json").write_text(json.dumps({"episodes": {"ep-1": record}}))
    assert f"slides/ep-1/{sa.ART_TAG}-a.jpg" in referenced_audio_keys(tmp_path / "state")
