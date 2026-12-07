"""Tests for the transcript-window fallback tier (GH#2859, review/62 §14.30)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

from citypods.chapter_title_transcript import (
    TRANSCRIPT_PROMPT_VERSION,
    build_transcript_title_job,
    chapter_transcript_windows,
    finalize_transcript_titles,
)
from citypods.compute.base import JobResult
from citypods.models import Episode
from citypods.provider_chapter_titles import LOCATOR_VERSION
from citypods.stages import ProviderChapterTitlesStage, StageContext, episode_needs_chapter_titles
from citypods.storage import LocalStorage

SAMPLE_VTT = (
    b"WEBVTT\n\n"
    b"00:00:05.000 --> 00:00:20.000\n"
    b"Good evening, welcome to the City Council meeting.\n\n"
    b"00:01:00.000 --> 00:01:30.000\n"
    b"Next is item 3C. We saw a spike in cat euthanasia at the animal shelter.\n\n"
    b"00:03:00.000 --> 00:03:45.000\n"
    b"Staff presentation on Regional Intelligence Center crime data.\n\n"
    b"00:06:00.000 --> 00:06:30.000\n"
    b"Item 4 is adjournment.\n"
)


def test_chapter_transcript_windows_uses_next_chapter_start():
    chapters = [
        {"title": "Call to Order", "start": 0.0, "end": 30.0},
        {"title": "Item 3C", "start": 60.0, "end": 120.0},
        {"title": "Item 3D", "start": 180.0, "end": 240.0},
        {"title": "Empty Gap", "start": 250.0, "end": 260.0},
        {"title": "Adjournment", "start": 360.0},
    ]
    windows = chapter_transcript_windows(chapters, SAMPLE_VTT, "vtt")
    assert "City Council meeting" in windows[0]
    assert "cat euthanasia" in windows[1]
    assert "Regional Intelligence Center" in windows[2]
    assert windows[3] == ""
    assert "adjournment" in windows[4].lower()


def test_chapter_transcript_windows_bounds_long_section():
    vtt = (
        b"WEBVTT\n\n"
        b"00:00:01.000 --> 00:00:10.000\n"
        + (b"alpha " * 60)
        + b"\n\n00:00:20.000 --> 00:00:30.000\n"
        + (b"omega " * 60)
        + b"\n"
    )
    windows = chapter_transcript_windows(
        [{"title": "Item 1", "start": 0.0}], vtt, "vtt", max_chars=200
    )
    assert len(windows[0]) <= 200
    assert "alpha" in windows[0]
    assert "omega" in windows[0]


def test_build_and_finalize_transcript_titles():
    chapters = [{"title": "Item 3C", "start": 60.0, "end": 180.0}]
    excerpts = ["Item 3C covers the animal shelter cat euthanasia report in November."]
    job = build_transcript_title_job(
        episode_uid="ep-1",
        body="City Council",
        published="2026-12-01T00:00:00+00:00",
        transcript_source_hash="txhash",
        chapters=chapters,
        excerpts=excerpts,
        rows=[("c0", 0)],
        model="zai/glm-5.3-flash",
    )
    assert "animal shelter cat euthanasia" in job.inputs["messages"][1]["content"]

    accepted, failed = finalize_transcript_titles(
        {
            "c0": {
                "id": "c0",
                "short_title": "Animal shelter cat euthanasia",
                "standard_title": "Animal shelter cat euthanasia report for November",
            }
        },
        chapters=chapters,
        excerpts=excerpts,
        rows=[("c0", 0)],
        model="zai/glm-5.3-flash",
        route_id="route-1",
        recipe=job.recipe_hash,
    )
    assert not failed
    assert accepted["c0"]["match"] == "transcript"
    assert accepted["c0"]["prompt_version"] == TRANSCRIPT_PROMPT_VERSION

    # Position-only repeats and ungrounded titles are rejected.
    rejected: dict[str, dict] = {}
    accepted2, failed2 = finalize_transcript_titles(
        {
            "c0": {
                "id": "c0",
                "short_title": "Item 3C",
                "standard_title": "Item 3C",
            }
        },
        chapters=chapters,
        excerpts=excerpts,
        rows=[("c0", 0)],
        model="zai/glm-5.3-flash",
        route_id=None,
        recipe=job.recipe_hash,
        rejected=rejected,
    )
    assert not accepted2
    assert failed2 == {"c0": ["position_only"]}
    assert "c0" in rejected


def test_stage_reopens_for_transcript_backfill_and_upgrades_fallback(tmp_path, monkeypatch):
    storage = LocalStorage(tmp_path, "https://example.test")
    agenda_key = "documents/src/ep-1/agenda.txt"
    tx_key = "transcripts/src/ep-1.vtt"
    for key, payload in ((agenda_key, b"1. Call to Order\n"), (tx_key, SAMPLE_VTT)):
        p = storage._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)

    ep = Episode(
        uid="ep-1",
        guid="ep-1",
        title="Meeting",
        published=datetime(2026, 12, 1, tzinfo=UTC),
        video_url="https://example.test/ep-1.mp4",
        source_chapters=[
            {"title": "Call to Order", "start": 0.0, "end": 60.0},
            {"title": "Item 3C", "start": 60.0, "end": 180.0},
        ],
        links={"agenda_text_artifact_key": agenda_key},
    )
    from citypods.stages import _chapter_title_rows, _chapter_titles_identity

    chapters, ids = _chapter_title_rows(ep)
    identity = _chapter_titles_identity(ep, chapters, ids)
    ep.provider_chapter_titles = {
        **identity,
        "locator_version": LOCATOR_VERSION,
        "status": "completed",
        "titles": {
            ids[0]: {"short": "Call to Order", "standard": "Call to Order", "match": "item"},
            ids[1]: {"short": "Item 3C", "standard": "Item 3C", "match": "absent"},
        },
        "abstained": [],
        "failures": {},
        "pending": [],
        "provider_fallbacks": [],
    }
    # Without transcript_key, episode stays completed.
    assert not episode_needs_chapter_titles(ep)

    # Once ASR backfill sets transcript_key, the position-only chapter reopens.
    ep.transcript_key = tx_key
    ep.transcript_format = "vtt"
    assert episode_needs_chapter_titles(ep)

    monkeypatch.setattr(
        "citypods.provider_chapter_titles.chain_models",
        lambda: ("zai/glm-5.3-flash",),
    )

    def fake_dispatch(storage_arg, jobs):
        out = []
        for job in jobs:
            assert "cat euthanasia" in job.inputs["messages"][1]["content"]
            payload = {
                "chapters": [
                    {
                        "id": ids[1],
                        "short_title": "Shelter cat euthanasia spike",
                        "standard_title": "Animal shelter cat euthanasia spike",
                    }
                ]
            }
            out.append(
                JobResult(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    output=json.dumps(payload),
                )
            )
        return out

    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", fake_dispatch)

    ctx = StageContext(
        ffmpeg="ffmpeg",
        max_kbps=96,
        dry_run=False,
        storage=storage,
        provider_chapter_titles_enabled=True,
        chapter_titles_bundle_meetings=True,
    )
    city = SimpleNamespace(slug="test-city", full_artifact_episodes=100, max_episodes=100)
    stats = ProviderChapterTitlesStage().process(None, city, [ep], ctx)

    assert stats.ran == 1
    assert ep.provider_chapter_titles["status"] == "completed"
    assert ep.provider_chapter_titles["transcript_key"] == tx_key
    assert ep.provider_chapter_titles["titles"][ids[1]]["short"] == "Shelter cat euthanasia spike"
    assert ep.provider_chapter_titles["titles"][ids[1]]["match"] == "transcript"
    assert not episode_needs_chapter_titles(ep)
