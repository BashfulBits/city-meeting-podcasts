"""review/62 §13.3–13.5 (GH#2859): the LLM-titles-only encode gate and the one chapter renderer."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from citypods import embedded_chapters as ec
from citypods.id3_chapters import parse_tag, tag_length
from citypods.models import City, Episode
from citypods.provider_chapter_titles import LOCATOR_VERSION
from citypods.stages import _chapter_title_rows, _chapter_titles_identity
from citypods.storage.local import LocalStorage

AGENDA_KEY = "agendas/ep-1.txt"
CHAPTERS = [
    {"start": 43.0, "title": "Item 2"},
    {"start": 120.0, "title": "Item 3"},
    {"start": 300.0, "title": "Item 4"},
]
SHORT = ["Acme Paving street contract", "100 Oak Street rezoning", "Adjournment"]
DURATION = 600.0
JPEG_A, JPEG_B, JPEG_C, JPEG_D = (b"\xff\xd8A", b"\xff\xd8B", b"\xff\xd8C", b"\xff\xd8D")


def _city() -> City:
    return City(
        slug="testville",
        provider="civicplus",
        source={"feed_url": "https://example.com/feed"},
        podcast_title="Testville Council",
        podcast_author="City of Testville",
        podcast_email="test@example.com",
        podcast_description="Testville meeting recordings",
    )


def _episode(uid: str = "ep-1", published: datetime | None = None) -> Episode:
    ep = Episode(
        guid=f"guid-{uid}",
        uid=uid,
        title="City Council Regular Meeting",
        published=published or datetime(2026, 8, 1, tzinfo=UTC),
        video_url="https://example.com/video.mp4",
        media_kind="direct",
        body="City Council",
        description="Regular meeting.",
    )
    ep.source_chapters = [dict(ch) for ch in CHAPTERS]
    ep.links = {"agenda_text_artifact_key": AGENDA_KEY}
    ep.audio_key = f"granicus/testville/{uid}-spec1.m4a"
    ep.hosted_audio_url = f"https://cdn.example/{ep.audio_key}"
    ep.audio_bytes = 12345
    return ep


def _ids(ep: Episode) -> list[str]:
    return _chapter_title_rows(ep)[1]


def _finish(ep: Episode, shorts: list[str] = SHORT, **extra) -> Episode:
    chapters, ids = _chapter_title_rows(ep)
    ep.provider_chapter_titles = {
        **_chapter_titles_identity(ep, chapters, ids),
        "titles": {
            cid: {"standard": f"{short} (standard)", "short": short}
            for cid, short in zip(ids, shorts, strict=True)
            if short is not None
        },
        "abstained": [],
        "failures": {},
        "pending": [],
        "provider_fallbacks": [],
        "status": "completed",
        "locator_version": LOCATOR_VERSION,
        **extra,
    }
    return ep


def _slides() -> list[ec.SlideArt]:
    base = "https://cdn.example/slides"
    return [
        ec.SlideArt(0.0, 70.0, f"{base}/a.jpg", JPEG_A),  # on screen at chapter 0's start
        ec.SlideArt(70.0, 100.0, f"{base}/b.jpg", JPEG_B),  # chapter 0, s2
        ec.SlideArt(100.0, 130.0, f"{base}/c.jpg", JPEG_C),  # chapter 0, s3; still up at 120
        ec.SlideArt(200.0, 250.0, f"{base}/d.jpg", JPEG_D),  # chapter 1, s2
    ]


# ---------------------------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------------------------


def test_gate_finished_only_with_every_short_title():
    gate = ec.title_gate(_finish(_episode()))
    assert gate.status == ec.GATE_FINISHED and gate.eligible
    assert list(gate.titles.values()) == SHORT


def test_gate_pending_states():
    ep = _episode()
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "not-started")
    _finish(ep, status="pending")
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "in-flight")
    # A state from an older agenda locator waits for the lane to reopen it (review/62 §14.29).
    _finish(ep, locator_version="1")
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "reopen")


def test_gate_fallback_chapters_use_the_title_cased_provider_title():
    ep = _episode()
    ep.source_chapters[2]["title"] = (
        "DISCUSSION AND ACTION ON THE PURCHASE OF TWO AMBULANCES FOR THE EMS DEPARTMENT"
    )
    ids = _ids(ep)
    _finish(ep, [SHORT[0], SHORT[1], None], provider_fallbacks=[ids[2]])
    gate = ec.title_gate(ep)
    assert gate.status == ec.GATE_FINISHED and gate.eligible
    assert gate.reason == "provider-fallbacks"
    assert list(gate.titles.values()) == [
        SHORT[0],
        SHORT[1],
        "Discussion and Action on the Purchase of Two\u2026",
    ]
    assert len(gate.titles[ids[2]]) == ec.EMBED_TITLE_LIMIT


def test_gate_abstention_or_overlong_short_title_falls_back():
    ep = _finish(_episode(), [SHORT[0], SHORT[1], None])
    ep.provider_chapter_titles["abstained"] = [_ids(ep)[2]]
    gate = ec.title_gate(ep)
    assert gate.eligible and gate.reason == "abstained"
    assert gate.titles[_ids(ep)[2]] == "Item 4"
    long = "x" * (ec.EMBED_TITLE_LIMIT + 1)
    gate = ec.title_gate(_finish(_episode(), [SHORT[0], long, SHORT[2]]))
    assert gate.eligible and gate.reason == "short-title"
    assert list(gate.titles.values()) == [SHORT[0], "Item 3", SHORT[2]]
    exact = "x" * ec.EMBED_TITLE_LIMIT
    gate = ec.title_gate(_finish(_episode(), [SHORT[0], exact, SHORT[2]]))
    assert gate.eligible and gate.reason == ""


def test_gate_untitled_only_without_a_provider_title_to_fall_back_on():
    ep = _episode()
    ep.source_chapters[2]["title"] = "   "
    _finish(ep, [SHORT[0], SHORT[1], None], provider_fallbacks=[_ids(ep)[2]])
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_UNTITLED, "no-provider-title")


def test_gate_reset_by_chapter_change_agenda_change_or_prompt_version():
    ep = _finish(_episode())
    ep.source_chapters[1]["title"] = "Item 3 (amended)"
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "reset")

    ep = _finish(_episode())
    ep.links["agenda_text_artifact_key"] = "agendas/ep-1-v2.txt"
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "reset")

    ep = _finish(_episode())
    ep.provider_chapter_titles["prompt_version"] = "titles-v0"
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "reset")


def test_gate_scope():
    ep = _episode()
    ep.source_chapters = []
    assert ec.title_gate(ep).status == ec.GATE_NOT_APPLICABLE
    ep = _episode()
    ep.links = {}
    assert ec.title_gate(ep).status == ec.GATE_NO_AGENDA


GENERATED = [
    {"start": 13.72, "title": "Call to Order", "generated": True, "agenda_item_index": 0},
    {"start": 51.22, "title": "Approval of Minutes for March 9, 2015", "generated": True},
    {"start": 300.0, "title": "Adjournment", "generated": True},
]


@pytest.mark.parametrize("field", ["chapters", "generated_chapters"])
def test_gate_covers_chapters_we_made_ourselves(field):
    """Our own chapters are titled by the same lane and encode once it has finished them."""
    from citypods.stages import episode_needs_chapter_titles

    ep = _episode()
    ep.source_chapters = []
    setattr(ep, field, [dict(ch) for ch in GENERATED])
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "not-started")
    assert episode_needs_chapter_titles(ep)

    _finish(ep, ["Call to order", "Minutes for March 9, 2015", "Adjournment"])
    gate = ec.title_gate(ep)
    assert gate.status == ec.GATE_FINISHED and gate.eligible
    assert not episode_needs_chapter_titles(ep)
    plan = ec.build_plan(ep, gate.titles, DURATION)
    assert [e.title for e in plan] == ["Call to order", "Minutes for March 9, 2015", "Adjournment"]
    assert plan[0].start_ms == 0


def test_a_generated_only_episode_reaches_the_mp3_step():
    """No provider chapters needed: a finished generated-only episode is admitted to encode."""
    ep = _episode()
    ep.source_chapters = []
    ep.generated_chapters = [dict(ch) for ch in GENERATED]
    assert not ec.episode_needs_embedded_audio(ep)  # titles not finished
    _finish(ep, ["Call to order", "Minutes for March 9, 2015", "Adjournment"])
    assert ec.episode_needs_embedded_audio(ep)


def test_gate_generated_chapters_wait_for_the_agenda_and_reset_on_change():
    ep = _episode()
    ep.source_chapters = []
    ep.generated_chapters = [dict(ch) for ch in GENERATED]
    ep.links = {}
    assert ec.title_gate(ep).status == ec.GATE_NO_AGENDA
    ep.links = {"agenda_text_artifact_key": AGENDA_KEY}
    _finish(ep, ["Call to order", "Minutes for March 9, 2015", "Adjournment"])
    assert ec.title_gate(ep).eligible
    ep.generated_chapters[1]["start"] = 60.0  # a regenerated boundary
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "reset")


PART_MARKERS = [
    {"start": 0.0, "end": 3000.0, "title": "Dallas Park Board (Part 1 of 2)"},
    {"start": 3000.0, "end": 6000.0, "title": "Dallas Park Board (Part 2 of 2)"},
]


def test_concat_part_markers_are_not_agenda_chapters():
    """Served-only "(Part 1 of 2)" markers name no agenda item: the lane never titles them."""
    from citypods.stages import episode_needs_chapter_titles

    ep = _episode()
    ep.source_chapters = []
    ep.chapters = [dict(ch) for ch in PART_MARKERS]
    assert ec.title_gate(ep).status == ec.GATE_NOT_APPLICABLE
    assert not episode_needs_chapter_titles(ep)
    # With generated chapters alongside, those stand in for the markers.
    ep.generated_chapters = [dict(ch) for ch in GENERATED]
    chapters, _ids = _chapter_title_rows(ep)
    assert [c["title"] for c in chapters] == [c["title"] for c in GENERATED]
    assert ec.title_gate(ep) == ec.TitleGate(ec.GATE_PENDING, "not-started")


def test_provider_chapters_win_over_generated_ones():
    ep = _episode()
    ep.generated_chapters = [dict(ch) for ch in GENERATED]
    chapters, _ids = _chapter_title_rows(ep)
    assert [c["title"] for c in chapters] == [c["title"] for c in CHAPTERS]


# ---------------------------------------------------------------------------------------------
# The plan: C4 layout
# ---------------------------------------------------------------------------------------------


def _plan(ep=None, slides=()):
    ep = ep or _finish(_episode())
    return ec.build_plan(ep, ec.title_gate(ep).titles, DURATION, slides)


def test_c4_layout():
    plan = _plan(slides=_slides())
    agenda = [e for e in plan if e.toc]
    nested = [e for e in plan if not e.toc]
    # Agenda chapters: first at 0, each runs to the next agenda start, last to the end.
    assert [(e.start_ms, e.end_ms) for e in agenda] == [
        (0, 120_000),
        (120_000, 300_000),
        (300_000, 600_000),
    ]
    assert [e.title for e in agenda] == SHORT
    # The slide on screen at a chapter's start is the chapter's art (s1).
    assert [e.img for e in agenda] == [
        "https://cdn.example/slides/a.jpg",
        "https://cdn.example/slides/c.jpg",
        None,
    ]
    # Later slides are nested, outside the CTOC, numbered from 2 within their chapter.
    assert [(e.element_id, e.title, e.start_ms, e.end_ms) for e in nested] == [
        ("ch0s2", f"{SHORT[0]} - s2", 70_000, 100_000),
        ("ch0s3", f"{SHORT[0]} - s3", 100_000, 120_000),
        ("ch1s2", f"{SHORT[1]} - s2", 200_000, 300_000),
    ]


def test_no_art_means_no_slide_entries():
    plan = _plan()
    assert all(e.toc for e in plan) and len(plan) == 3


def test_same_second_starts_keep_the_first_and_late_chapters_drop():
    ep = _episode()
    ep.source_chapters = [
        {"start": 0.0, "title": "Item 2"},
        {"start": 0.4, "title": "Item 3"},
        {"start": 700.0, "title": "Item 4"},
    ]
    plan = _plan(_finish(ep))
    assert [(e.title, e.end_ms) for e in plan] == [(SHORT[0], 600_000)]


def test_id3_tag_c4_frames():
    slides = _slides()
    plan = _plan(slides=slides)
    tag = ec.id3_tag(plan, {ec._sha(s.data): s for s in slides})
    parsed = parse_tag(tag + b"\xff\xfb\x90\x00")
    assert parsed.toc_flags == 0x03  # top-level, ordered
    assert parsed.toc_children == ["ch0", "ch1", "ch2"]
    frames = {c["element_id"]: c for c in parsed.chapters}
    assert set(frames) == {e.element_id for e in plan}
    for entry in plan:
        frame = frames[entry.element_id]
        assert (frame["start_ms"], frame["end_ms"], frame["title"]) == (
            entry.start_ms,
            entry.end_ms,
            entry.title,
        )
    assert frames["ch0"]["image"].data == JPEG_A
    assert frames["ch0s2"]["image"].data == JPEG_B
    assert frames["ch1"]["image"].data == JPEG_C
    assert frames["ch2"]["image"] is None


# ---------------------------------------------------------------------------------------------
# JSON / MP3 / notes consistency
# ---------------------------------------------------------------------------------------------


def test_json_sidecar_matches_the_ctoc_and_has_no_slide_entries():
    slides = _slides()
    plan = _plan(slides=slides)
    parsed = parse_tag(ec.id3_tag(plan))
    toc = [c for c in parsed.chapters if c["element_id"] in parsed.toc_children]
    doc = json.loads(ec.chapters_json(plan))["chapters"]
    assert [(c["startTime"] * 1000, c["title"]) for c in doc] == [
        (c["start_ms"], c["title"]) for c in toc
    ]
    assert all("toc" not in c for c in doc)
    assert doc[0]["startTime"] == 0  # Dallas: the provider's first start was 43 s
    assert [c["endTime"] for c in doc] == [120, 300, 600]
    assert len(doc) == len({c["startTime"] for c in doc})  # no duplicate trailing entries


def test_notes_toc_lists_agenda_chapters_only():
    plan = _plan(slides=_slides())
    lines = ec.toc_lines(plan)
    assert lines == [
        f"0:00:00 {SHORT[0]}",
        f"0:02:00 {SHORT[1]}",
        f"0:05:00 {SHORT[2]}",
    ]
    assert not any(re.search(r" - s\d+$", line) for line in lines)
    assert "- s2" not in ec.toc_html(plan) and "- s2" not in ec.toc_text(plan)


def test_notes_toc_needs_three_chapters():
    ep = _episode()
    ep.source_chapters = ep.source_chapters[:2]
    assert ec.toc_lines(_plan(_finish(ep, SHORT[:2]))) == []


# ---------------------------------------------------------------------------------------------
# The MP3 step
# ---------------------------------------------------------------------------------------------

FAKE_MP3 = b"\xff\xfb\x90\x00" * 64


class _Runner:
    def __init__(self):
        self.calls = 0
        self.cmds: list[list[str]] = []
        self.timeouts: list[float] = []

    def __call__(self, cmd, timeout):
        self.timeouts.append(timeout)
        self.calls += 1
        self.cmds.append(list(cmd))
        assert "libmp3lame" in cmd
        Path(cmd[-1]).write_bytes(FAKE_MP3)


def _storage(tmp_path, *eps):
    storage = LocalStorage(tmp_path / "store", "https://cdn.example")
    for ep in eps:
        path = storage._path(ep.audio_key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"m4a")
    return storage


def _materialize(storage, eps, runner, **kw):
    return ec.materialize_embedded_audio(
        eps,
        storage=storage,
        ffmpeg_binary="ffmpeg",
        kbps=96,
        probe=lambda _p: DURATION,
        run=runner,
        **kw,
    )


def test_chapter_set_hash_keeps_the_lame_96_keys_unchanged():
    import hashlib

    plan = _plan()
    legacy_payload = [ec.RENDERER_VERSION, [entry.to_dict() for entry in plan]]
    expected = hashlib.sha256(json.dumps(legacy_payload, sort_keys=True).encode()).hexdigest()[:16]
    assert ec.chapter_set_hash(plan) == expected
    assert ec.chapter_set_hash(plan, "lame", 96) == expected
    assert ec.chapter_set_hash(plan, "flame") != expected
    assert ec.chapter_set_hash(plan, kbps=64) != expected
    assert ec.chapter_set_hash(plan, "flame", 64) not in {
        ec.chapter_set_hash(plan, "flame"),
        ec.chapter_set_hash(plan, kbps=64),
    }
    with pytest.raises(ValueError, match="invalid MP3 bitrate"):
        ec.chapter_set_hash(plan, kbps=0)


def test_transcode_args_flame_switch_only_adds_flag_when_enabled(tmp_path):
    src, dest = tmp_path / "in.m4a", tmp_path / "out.mp3"
    lame = ec.transcode_args("ffmpeg", src, dest, 96)
    assert "-flame" not in lame and lame[-1] == str(dest)
    flame = ec.transcode_args("ffmpeg", src, dest, 64, encoder="flame")
    assert flame[flame.index("-flame") + 1] == "1" and flame[-1] == str(dest)
    assert flame[flame.index("-b:a") + 1] == "64k"
    with pytest.raises(ValueError, match="unknown MP3 encoder"):
        ec.transcode_args("ffmpeg", src, dest, 96, encoder="bogus")


def test_flame_mp3_gets_its_own_key_and_record(tmp_path):
    from citypods.stages import AudioStage, stage_is_dirty

    ep = _finish(_episode())
    city = _city()
    storage = _storage(tmp_path, ep)
    runner = _Runner()
    _materialize(storage, [ep], runner)
    lame = dict(ep.embedded_audio)
    assert lame["encoder"] == "lame" and lame["kbps"] == 96
    assert not ec.episode_needs_embedded_audio(ep)
    assert ec.episode_needs_embedded_audio(ep, encoder="flame")
    stage = AudioStage()
    assert not stage_is_dirty(stage, ep, city, embedded_chapters_enabled=True)
    assert stage_is_dirty(
        stage, ep, city, embedded_chapters_enabled=True, embedded_chapters_flame_enabled=True
    )

    stats = _materialize(storage, [ep], runner, encoder="flame")
    assert stats.transcoded == 1 and not stats.errors and runner.calls == 2
    flame = dict(ep.embedded_audio)
    assert flame["encoder"] == "flame" and flame["kbps"] == 96
    assert flame["key"] != lame["key"] and flame["chapter_set"] != lame["chapter_set"]
    assert runner.cmds[-1][runner.cmds[-1].index("-flame") + 1] == "1"
    assert ec.audit_episode_sync(ep, storage._path(flame["key"]).read_bytes()) == []
    assert storage._path(lame["key"]).exists()  # the stock-LAME object is untouched
    assert not ec.episode_needs_embedded_audio(ep, encoder="flame")
    assert ec.episode_needs_embedded_audio(ep, encoder="lame")


def test_kbps_change_gets_its_own_key_and_retranscodes(tmp_path):
    from citypods.stages import AudioStage, stage_is_dirty

    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    runner = _Runner()
    _materialize(storage, [ep], runner)
    first = dict(ep.embedded_audio)
    assert ec.audit_episode_sync(ep, storage._path(first["key"]).read_bytes()) == []

    assert ec.episode_needs_embedded_audio(ep, kbps=64)
    assert stage_is_dirty(
        AudioStage(), ep, _city(), embedded_chapters_enabled=True, embedded_chapters_mp3_kbps=64
    )
    stats = ec.materialize_embedded_audio(
        [ep],
        storage=storage,
        ffmpeg_binary="ffmpeg",
        kbps=64,
        probe=lambda _p: DURATION,
        run=runner,
    )
    assert stats.transcoded == 1 and stats.retagged == 0 and not stats.errors
    second = dict(ep.embedded_audio)
    assert second["kbps"] == 64 and second["key"] != first["key"]
    cmd = runner.cmds[-1]
    assert cmd[cmd.index("-b:a") + 1] == "64k" and "-flame" not in cmd
    assert ec.audit_episode_sync(ep, storage._path(second["key"]).read_bytes()) == []
    assert storage._path(first["key"]).exists()  # old MP3 keeps serving until replaced, then GC
    assert not ec.episode_needs_embedded_audio(ep, kbps=64)
    assert ec.episode_needs_embedded_audio(ep, kbps=96)


def test_embed_chapters_passes_encoder_and_kbps_from_context(tmp_path):
    from citypods.stages import StageContext, StageStats, _embed_chapters

    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    ctx = StageContext(storage=storage, ffmpeg=None, max_kbps=96, dry_run=False)
    ctx.embedded_chapters_flame_enabled = True
    ctx.embedded_chapters_mp3_kbps = 64
    captured = {}
    import citypods.embedded_chapters as module

    def fake(_episodes, **kw):
        captured.update(kw)
        return module.EmbedStats()

    original = module.materialize_embedded_audio
    module.materialize_embedded_audio = fake
    try:
        _embed_chapters(_city(), [ep], ctx, StageStats("audio"))
    finally:
        module.materialize_embedded_audio = original
    assert captured["kbps"] == 64 and captured["encoder"] == "flame"


def test_audit_rejects_an_unknown_stored_encoder(tmp_path):
    ep = _served(tmp_path)
    ep.embedded_audio["encoder"] = "bogus"
    issues = ec.audit_episode_sync(ep)
    assert any("encoder/bitrate" in issue for issue in issues)


def test_audit_rejects_an_explicit_zero_bitrate(tmp_path):
    ep = _served(tmp_path)
    ep.embedded_audio["kbps"] = 0
    issues = ec.audit_episode_sync(ep)
    assert any("encoder/bitrate" in issue for issue in issues)


def _fallback_episode(uid: str) -> Episode:
    ep = _episode(uid)
    return _finish(ep, [SHORT[0], SHORT[1], None], provider_fallbacks=[_ids(ep)[2]])


def test_only_finished_episodes_are_encoded(tmp_path):
    finished = _finish(_episode("a"))
    pending = _episode("b")
    fallback = _fallback_episode("c")
    storage = _storage(tmp_path, finished, pending, fallback)
    runner = _Runner()
    stats = _materialize(storage, [finished, pending, fallback], runner)
    # A chapter every model failed no longer holds the episode back (§14.19).
    assert runner.calls == 2 and stats.transcoded == 2
    assert stats.gate == {"finished": 2, "pending": 1}
    assert not pending.embedded_audio and fallback.embedded_audio
    assert [e.title for e in ec.served_plan(fallback)] == [SHORT[0], SHORT[1], "Item 4"]

    record = finished.embedded_audio
    assert record["key"].endswith(f"-ch{record['chapter_set']}.mp3")
    assert record["key"].startswith("granicus/testville/a-spec1-")
    assert record["source_key"] == finished.audio_key and record["duration_ms"] == 600_000
    stored = storage._path(record["key"]).read_bytes()
    assert record["bytes"] == len(stored)
    assert stored[tag_length(stored) :] == FAKE_MP3  # audio untouched behind the tag
    assert [c["title"] for c in parse_tag(stored).chapters] == SHORT
    assert [e.title for e in ec.served_plan(finished)] == SHORT
    # Up to date on the next pass: nothing is uploaded again.
    again = _materialize(storage, [finished], runner)
    assert again.current == 1 and runner.calls == 2


def test_reset_keeps_serving_then_rewrites_only_the_tag(tmp_path):
    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    runner = _Runner()
    _materialize(storage, [ep], runner)
    first = dict(ep.embedded_audio)

    # A new agenda resets the titles: the episode is pending, its MP3 keeps serving.
    ep.links["agenda_text_artifact_key"] = "agendas/ep-1-v2.txt"
    stats = _materialize(storage, [ep], runner)
    assert stats.gate == {"pending": 1} and ep.embedded_audio == first
    assert ec.status_counts([ep])["mp3_awaiting_titles"] == 1

    # New titles finish: one ID3 rewrite of the existing MP3, no transcode.
    _finish(ep, ["Paving contract", SHORT[1], SHORT[2]])
    stats = _materialize(storage, [ep], runner)
    assert stats.retagged == 1 and runner.calls == 1
    assert ep.embedded_audio["key"] != first["key"]
    rewritten = storage._path(ep.embedded_audio["key"]).read_bytes()
    assert rewritten[tag_length(rewritten) :] == FAKE_MP3
    assert parse_tag(rewritten).chapters[0]["title"] == "Paving contract"


def test_failures_back_off_and_the_cap_meters_uploads(tmp_path):
    newest = _finish(_episode("new", datetime(2026, 9, 1, tzinfo=UTC)))
    older = _finish(_episode("old"))
    storage = _storage(tmp_path, newest)  # `older` has no M4A in storage
    runner = _Runner()
    stats = _materialize(storage, [older, newest], runner, max_per_run=1)
    assert stats.transcoded == 1 and newest.embedded_audio.get("url")
    assert stats.deferred == {"run-cap": 1}

    stats = _materialize(storage, [older], runner)
    assert stats.errors and older.embedded_audio["failed"]["error"]
    stats = _materialize(storage, [older], runner)
    assert stats.deferred == {"recent-failure": 1}
    later = datetime.now(UTC) + ec.RETRY_AFTER + timedelta(minutes=1)
    stats = _materialize(storage, [older], runner, now=later)
    assert stats.errors


# ---------------------------------------------------------------------------------------------
# Serving: feed, sidecar, records
# ---------------------------------------------------------------------------------------------


def _served(tmp_path) -> Episode:
    ep = _finish(_episode())
    _materialize(_storage(tmp_path, ep), [ep], _Runner())
    return ep


def test_feed_serves_the_mp3_its_json_and_the_notes_toc(tmp_path):
    from citypods.feeds import build_rss, chapters_json

    ep = _served(tmp_path)
    xml = build_rss(_city(), [ep], "audio", "https://x", embedded_chapters=True)
    mp3 = ep.embedded_audio
    assert f'<enclosure url="{mp3["url"]}" type="audio/mpeg" length="{mp3["bytes"]}"/>' in xml
    description = re.search(r"<description>(.*?)</description>", xml.split("<item>")[1], re.S)
    assert description and "0:02:00 100 Oak Street rezoning" in description.group(1)
    notes = re.search(r"<content:encoded><!\[CDATA\[(.*?)\]\]>", xml, re.S).group(1)
    assert "0:00:00 Acme Paving street contract" in notes and " - s" not in notes
    doc = json.loads(chapters_json(ep, embedded_chapters=True))["chapters"]
    assert [c["title"] for c in doc] == [
        line.split(" ", 1)[1] for line in ec.toc_lines(ec.served_plan(ep))
    ]


def test_serving_off_keeps_the_m4a_with_its_real_length(tmp_path):
    from citypods.feeds import build_rss, chapters_json

    ep = _served(tmp_path)
    xml = build_rss(_city(), [ep], "audio", "https://x")
    assert f'<enclosure url="{ep.hosted_audio_url}" type="audio/mp4" length="12345"/>' in xml
    assert "Chapters" not in xml
    assert chapters_json(ep) == chapters_json(_episode())


def test_unknown_size_keeps_length_zero():
    from citypods.feeds import audio_enclosure

    ep = _episode()
    ep.audio_bytes = None
    assert audio_enclosure(ep)[2] == "0"
    ep.hosted_audio_url = None
    ep.audio_key = None
    assert audio_enclosure(ep) == ("https://example.com/video.mp4", "audio/mp4", "0")


def test_pending_episode_without_mp3_serves_today_output():
    from citypods.feeds import build_rss

    ep = _episode()
    xml = build_rss(_city(), [ep], "audio", "https://x", embedded_chapters=True)
    assert 'type="audio/mp4"' in xml and "Chapters" not in xml


def test_record_round_trip_and_gc_keeps_the_mp3(tmp_path):
    from citypods.records import episode_to_record, record_to_episode, referenced_audio_keys

    ep = _served(tmp_path)
    rec = episode_to_record(ep)
    assert record_to_episode(rec).embedded_audio == ep.embedded_audio
    state = tmp_path / "state" / "sources" / "testville"
    state.mkdir(parents=True)
    (state / "episodes.json").write_text(json.dumps({"episodes": {ep.uid: rec}}))
    keys = referenced_audio_keys(tmp_path / "state")
    assert {ep.audio_key, ep.embedded_audio["key"]} <= keys


def test_status_counts():
    eps = [
        _finish(_episode("a")),
        _episode("b"),
        _fallback_episode("c"),
    ]
    counts = ec.status_counts(eps)
    assert counts["by_gate"] == {"finished": 2, "pending": 1}
    assert counts["by_reason"] == {"finished:provider-fallbacks": 1, "pending:not-started": 1}
    assert counts["on_mp3"] == 0
    assert counts["mp3_by_format"] == {}
    # Chapter-level sources cover the two finished episodes only (3 chapters each).
    assert counts["chapter_titles"] == {
        "chapters": 6,
        "by_source": {"llm": 5, "provider_fallback": 1},
        "fallback_share": round(1 / 6, 4),
        "position_only_share": 0.0,
    }


def test_status_counts_reports_served_mp3_format_mix(tmp_path):
    lame = _finish(_episode("a"))
    flame = _finish(_episode("b"))
    legacy = _finish(_episode("c"))
    storage = _storage(tmp_path, lame, flame, legacy)
    runner = _Runner()
    _materialize(storage, [lame, legacy], runner)
    stats = ec.materialize_embedded_audio(
        [flame],
        storage=storage,
        ffmpeg_binary="ffmpeg",
        kbps=64,
        probe=lambda _p: DURATION,
        run=runner,
        encoder="flame",
    )
    assert stats.transcoded == 1 and not stats.errors
    legacy.embedded_audio.pop("encoder")
    legacy.embedded_audio.pop("kbps")
    counts = ec.status_counts([lame, flame, legacy])
    assert counts["on_mp3"] == 3
    assert counts["mp3_by_format"] == {"flame:64": 1, "lame:96": 2}


def test_gate_records_each_chapters_title_source():
    ep = _episode()
    ids = _ids(ep)
    _finish(
        ep,
        ["Item 2", "x" * 46, None],
        abstained=[ids[2]],
    )
    gate = ec.title_gate(ep)
    assert gate.eligible
    assert gate.sources == {
        ids[0]: ec.TITLE_SOURCE_POSITION_ONLY,
        ids[1]: ec.TITLE_SOURCE_INVALID_SHORT,
        ids[2]: ec.TITLE_SOURCE_ABSTAINED,
    }
    assert gate.reason == "abstained,short-title"
    assert ec.title_gate(_finish(_episode())).sources == dict.fromkeys(ids, ec.TITLE_SOURCE_LLM)


def test_status_counts_title_shares_with_no_finished_episodes():
    counts = ec.status_counts([_episode("b")])
    assert counts["chapter_titles"] == {
        "chapters": 0,
        "by_source": {},
        "fallback_share": 0.0,
        "position_only_share": 0.0,
    }


def test_title_gate_records_transcript_source_and_waits_for_the_lane():
    ep = _episode("tx-1")
    _chapters, ids = _chapter_title_rows(ep)
    _finish(ep, ["Call to Order", "Animal Shelter Cat Euthanasia", "Adjournment"])
    ep.provider_chapter_titles["titles"][ids[1]]["match"] = "transcript"
    gate = ec.title_gate(ep)
    assert gate.eligible
    assert gate.sources[ids[1]] == ec.TITLE_SOURCE_TRANSCRIPT
    counts = ec.status_counts([ep])
    assert counts["chapter_titles"]["by_source"] == {
        ec.TITLE_SOURCE_LLM: 2,
        ec.TITLE_SOURCE_TRANSCRIPT: 1,
    }
    assert counts["chapter_titles"]["fallback_share"] == 0.0

    # A new transcript alone does not hold the gate (the tier may be off); the lane reopens the
    # meeting by writing a pending transcript job, which the gate already waits for.
    ep2 = _episode("tx-2")
    _chapters2, ids2 = _chapter_title_rows(ep2)
    _finish(ep2, ["Call to Order", None, "Adjournment"], provider_fallbacks=[ids2[1]])
    ep2.transcript_key = "transcripts/tx-2.vtt"
    assert ec.title_gate(ep2).eligible
    ep2.provider_chapter_titles["status"] = "pending"
    assert ec.title_gate(ep2) == ec.TitleGate(ec.GATE_PENDING, "in-flight")


# ---------------------------------------------------------------------------------------------
# Real ffmpeg: the transcode and the tag survive a probe
# ---------------------------------------------------------------------------------------------


def _has_mp3_encoder() -> bool:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return False
    out = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True)
    return "libmp3lame" in out.stdout


@pytest.mark.skipif(not _has_mp3_encoder(), reason="needs ffmpeg with libmp3lame")
def test_real_transcode_has_probeable_chapters(tmp_path):
    from citypods.media import _probe_served_duration_secs

    ep = _finish(_episode())
    storage = LocalStorage(tmp_path / "store", "https://cdn.example")
    src = storage._path(ep.audio_key)
    src.parent.mkdir(parents=True)
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=d=600",
            "-c:a",
            "aac",
            str(src),
        ],
        check=True,
    )
    stats = ec.materialize_embedded_audio(
        [ep],
        storage=storage,
        ffmpeg_binary="ffmpeg",
        kbps=64,
        probe=lambda p: _probe_served_duration_secs(p, "ffmpeg"),
        art_for=lambda _ep: _slides(),
    )
    assert stats.transcoded == 1, stats.errors
    assert ep.embedded_audio["kbps"] == 64 and ep.embedded_audio["encoder"] == "lame"
    out = storage._path(ep.embedded_audio["key"])
    probe = json.loads(
        subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_chapters", str(out)],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    titles = [c["tags"].get("title") for c in probe["chapters"]]
    assert SHORT[0] in titles and f"{SHORT[0]} - s2" in titles
    assert len(probe["chapters"]) == len(ec.served_plan(ep))
    assert parse_tag(out.read_bytes()).chapters[0]["image"].data == JPEG_A


def test_a_missing_mp3_is_made_again_from_the_m4a(tmp_path):
    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    runner = _Runner()
    _materialize(storage, [ep], runner)
    storage._path(ep.embedded_audio["key"]).unlink()
    _finish(ep, ["Paving contract", SHORT[1], SHORT[2]])
    stats = _materialize(storage, [ep], runner)
    assert stats.transcoded == 1 and runner.calls == 2 and not stats.errors
    assert storage._path(ep.embedded_audio["key"]).exists()


def test_records_without_an_mp3_have_no_embedded_key():
    from citypods.records import episode_to_record

    assert "embedded" not in episode_to_record(_episode())["audio"]


def test_an_mp3_from_an_older_m4a_is_not_served(tmp_path):
    ep = _served(tmp_path)
    assert ec.served_plan(ep)
    ep.audio_key = "granicus/testville/ep-1-spec2.m4a"
    assert ec.served_plan(ep) == []


def test_a_stale_m4a_is_not_transcoded(tmp_path):
    ep = _finish(_episode())
    runner = _Runner()
    stats = _materialize(_storage(tmp_path, ep), [ep], runner, m4a_current=lambda _ep: False)
    assert stats.deferred == {"stale-m4a": 1} and runner.calls == 0


def test_the_upload_cap_is_shared_across_stage_calls(tmp_path):
    from citypods.stages import StageContext, StageStats, _embed_chapters

    eps = [_finish(_episode(uid)) for uid in ("a", "b")]
    storage = _storage(tmp_path, *eps)
    ctx = StageContext(storage=storage, ffmpeg=None, max_kbps=96, dry_run=False)
    ctx.embedded_chapters_per_run = 1
    calls = []
    import citypods.embedded_chapters as module

    def fake(episodes, **kw):
        calls.append(kw["reserve"]())
        assert callable(kw["release"])
        return module.EmbedStats()

    original = module.materialize_embedded_audio
    module.materialize_embedded_audio = fake
    try:
        for ep in eps:
            _embed_chapters(_city(), [ep], ctx, StageStats("audio"))
    finally:
        module.materialize_embedded_audio = original
    assert calls == [True, False]
    assert ctx.embedded_chapters_uploads == 1
    ctx.release_embedded_chapters_upload()
    assert ctx.embedded_chapters_uploads == 0


def test_a_missing_mp3_with_unchanged_titles_is_not_current(tmp_path):
    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    runner = _Runner()
    _materialize(storage, [ep], runner)
    key = ep.embedded_audio["key"]
    storage._path(key).unlink()
    stats = _materialize(storage, [ep], runner, present=storage.exists)
    assert stats.current == 0 and stats.transcoded == 1 and runner.calls == 2
    assert ep.embedded_audio["key"] == key and storage._path(key).exists()


def test_finished_titles_make_the_audio_stage_dirty(tmp_path):
    from citypods.stages import AudioStage, stage_is_dirty

    stage, city = AudioStage(), _city()
    pending = _episode()
    assert not ec.episode_needs_embedded_audio(pending)
    ep = _finish(_episode())
    assert ec.episode_needs_embedded_audio(ep)
    assert stage_is_dirty(stage, ep, city, embedded_chapters_enabled=True)

    _materialize(_storage(tmp_path, ep), [ep], _Runner())
    assert not ec.episode_needs_embedded_audio(ep)
    # A title reset that finishes again needs a tag rewrite, so the stage is dirty again.
    _finish(ep, ["Paving contract", SHORT[1], SHORT[2]])
    assert ec.episode_needs_embedded_audio(ep)
    assert stage_is_dirty(stage, ep, city, embedded_chapters_enabled=True)


# ---------------------------------------------------------------------------------------------
# Sync audit (§13.1 items 7–8, §13.4, §13.5 step (e))
# ---------------------------------------------------------------------------------------------


def test_sync_audit_distinct_images_per_chap_and_all_renderings(tmp_path):
    """Fixture with distinct APIC images per CHAP passes ID3, JSON, TOC and storage checks."""
    from citypods.audit import check_embedded_chapters_sync
    from citypods.feeds import build_rss

    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    stats = _materialize(storage, [ep], _Runner(), art_for=lambda _ep: _slides())
    assert stats.transcoded == 1 and not stats.errors

    # Verify distinct images actually landed on distinct CHAP frames (agenda + nested slides).
    mp3_bytes = storage._path(ep.embedded_audio["key"]).read_bytes()
    images = [ch["image"].data for ch in parse_tag(mp3_bytes).chapters if ch["image"] is not None]
    assert images == [JPEG_A, JPEG_B, JPEG_C, JPEG_C, JPEG_D]

    # Sync audit passes both with direct bytes and via storage byte-range reads.
    assert ec.audit_episode_sync(ep, mp3_bytes) == []
    assert ec.audit_episode_sync(ep, storage=storage) == []
    assert check_embedded_chapters_sync("testville", [ep], storage=storage) == []

    # Storage without get_range falls back to get_file.
    class _NoRangeStorage:
        def get_file(self, key, dest):
            return storage.get_file(key, dest)

    assert ec.audit_episode_sync(ep, storage=_NoRangeStorage()) == []

    # RSS description TOC and chapters JSON match the same agenda titles.
    rss = build_rss(_city(), [ep], "audio", "https://example.com", embedded_chapters=True)
    for line in ec.toc_lines(ec.served_plan(ep)):
        assert line in rss


def test_sync_audit_catches_id3_json_and_toc_drift(tmp_path):
    from citypods.audit import check_embedded_chapters_sync
    from citypods.id3_chapters import Id3Chapter, Id3Image, build_tag, replace_tag

    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)
    _materialize(storage, [ep], _Runner(), art_for=lambda _ep: _slides())
    mp3_key = ep.embedded_audio["key"]
    good_mp3 = storage._path(mp3_key).read_bytes()

    # Swapping one CHAP's APIC image is caught by digest check.
    plan = ec.served_plan(ep)
    swapped_tag = build_tag(
        Id3Chapter(
            element_id=e.element_id,
            start_ms=e.start_ms,
            end_ms=e.end_ms,
            title=e.title,
            image=Id3Image(JPEG_B if e.img_sha else b"", "image/jpeg") if e.img_sha else None,
            in_toc=e.toc,
        )
        for e in plan
    )
    swapped_mp3 = replace_tag(good_mp3, swapped_tag)
    issues = ec.audit_episode_sync(ep, swapped_mp3)
    assert any("APIC image digest mismatch" in msg for msg in issues)

    # Including a slide entry inside CTOC is caught.
    bad_toc_tag = build_tag(
        Id3Chapter(
            element_id=e.element_id,
            start_ms=e.start_ms,
            end_ms=e.end_ms,
            title=e.title,
            image=(
                Id3Image(
                    {ec._sha(b): b for b in (JPEG_A, JPEG_B, JPEG_C, JPEG_D)}[e.img_sha],
                    "image/jpeg",
                )
                if e.img_sha
                else None
            ),
            in_toc=True,
        )
        for e in plan
    )
    toc_issues = ec.audit_episode_sync(ep, replace_tag(good_mp3, bad_toc_tag))
    assert any("CTOC children" in msg for msg in toc_issues)

    # Malformed ID3 tag or missing hosted MP3 reports an error cleanly.
    assert any("missing or truncated" in msg for msg in ec.audit_episode_sync(ep, b"not-mp3"))
    storage._path(mp3_key).unlink()
    findings = check_embedded_chapters_sync("testville", [ep], storage=storage)
    assert len(findings) == 1 and findings[0].check == "embedded-chapter-sync"

    # Stored plan structural drift (gap between agenda chapters) is caught even offline.
    ep.embedded_audio["chapters"][0]["end_ms"] = 1000
    assert any("!= next start" in msg for msg in ec.audit_episode_sync(ep, good_mp3))

    # An MP3 from an older M4A falls back to M4A and is ignored by the sync audit.
    ep.audio_key = "granicus/testville/ep-1-spec2.m4a"
    assert ec.audit_episode_sync(ep, good_mp3) == []
    assert check_embedded_chapters_sync("testville", [ep], storage=storage) == []


def test_run_stages_admits_a_current_m4a_for_its_mp3():
    """A clean audio marker must not keep a finished episode from the MP3 step (step (e))."""
    from citypods.stages import StageContext, StageStats, _mark_stage_complete, run_stages

    class _Audio:
        name = "audio"
        version = "test"

        def __init__(self):
            self.seen: list[str] = []

        def process(self, provider, city, episodes, ctx):
            self.seen.extend(ep.uid for ep in episodes)
            return StageStats(self.name)

    city, stage = _city(), _Audio()
    ep = _finish(_episode())
    _mark_stage_complete(stage, [ep], city, StageStats("audio"))

    off = StageContext(storage=None, ffmpeg=None, max_kbps=96, dry_run=False)
    run_stages(None, city, [ep], [stage], off, quiet=True)
    assert stage.seen == []  # flag off: the completed M4A marker keeps it clean

    on = StageContext(storage=None, ffmpeg=None, max_kbps=96, dry_run=False)
    on.embedded_chapter_overlays_enabled = True
    run_stages(None, city, [ep], [stage], on, quiet=True)
    assert stage.seen == [ep.uid]


def test_mp3_materialization_leaves_transcript_inputs_unchanged(tmp_path):
    """The chaptered MP3 must never invalidate ASR: it writes only ``embedded_audio``."""
    from citypods.records import transcript_media_hash
    from citypods.stages import _asr_recipe_hash

    ep = _finish(_episode())
    city = _city()
    before_media = transcript_media_hash(ep)
    before_recipe = _asr_recipe_hash(city, ep, None)
    storage = _storage(tmp_path, ep)
    runner = _Runner()
    stats = _materialize(storage, [ep], runner)
    assert stats.transcoded == 1 and runner.calls == 1
    assert ep.embedded_audio.get("key", "").endswith(".mp3")
    assert transcript_media_hash(ep) == before_media
    assert _asr_recipe_hash(city, ep, None) == before_recipe


def test_transcode_timeout_scales_with_the_recording_and_fits_the_step_tail(tmp_path):
    assert ec.transcode_timeout_seconds(None) == ec.TRANSCODE_TIMEOUT_MAX_SECONDS
    assert ec.transcode_timeout_seconds(600) == ec.TRANSCODE_TIMEOUT_MIN_SECONDS
    assert ec.transcode_timeout_seconds(12 * 3600) == 3600
    assert ec.transcode_timeout_seconds(30 * 3600) == ec.TRANSCODE_TIMEOUT_MAX_SECONDS

    ep = _finish(_episode())
    ep.served_duration_seconds = 12 * 3600.0
    runner = _Runner()
    _materialize(_storage(tmp_path, ep), [ep], runner)
    assert runner.timeouts == [3600]


def test_a_timed_out_transcode_is_recorded_and_backed_off(tmp_path):
    ep = _finish(_episode())
    storage = _storage(tmp_path, ep)

    def hang(cmd, timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)

    stats = _materialize(storage, [ep], hang)
    assert stats.errors and "timed out" in ep.embedded_audio["failed"]["error"]
    assert _materialize(storage, [ep], hang).deferred == {"recent-failure": 1}
