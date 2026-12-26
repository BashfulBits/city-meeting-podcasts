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
from citypods.compute.base import JobHandle, JobResult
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

    # A descriptive title with a number in neither the transcript nor the provider title fails
    # grounding on its own (not only through the position-only check).
    rejected3: dict[str, dict] = {}
    accepted3, failed3 = finalize_transcript_titles(
        {
            "c0": {
                "id": "c0",
                "short_title": "Shelter cat euthanasia 2099",
                "standard_title": "Animal shelter cat euthanasia report for 2099",
            }
        },
        chapters=chapters,
        excerpts=excerpts,
        rows=[("c0", 0)],
        model="zai/glm-5.3-flash",
        route_id=None,
        recipe=job.recipe_hash,
        rejected=rejected3,
    )
    assert not accepted3
    assert failed3["c0"] and "position_only" not in failed3["c0"]
    assert "c0" in rejected3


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
    assert not episode_needs_chapter_titles(ep, transcript_fallback=True)

    # Once ASR backfill sets transcript_key, the position-only chapter reopens, only with the
    # tier on (`provider_chapter_titles_transcript_fallback_enabled`).
    ep.transcript_key = tx_key
    ep.transcript_format = "vtt"
    assert not episode_needs_chapter_titles(ep)
    assert episode_needs_chapter_titles(ep, transcript_fallback=True)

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
    # Tier off: the completed meeting is not reopened and nothing is dispatched.
    before = json.dumps(ep.provider_chapter_titles, sort_keys=True)
    ProviderChapterTitlesStage().process(None, city, [ep], ctx)
    assert json.dumps(ep.provider_chapter_titles, sort_keys=True) == before

    ctx.chapter_titles_transcript_fallback = True
    stats = ProviderChapterTitlesStage().process(None, city, [ep], ctx)

    assert stats.ran == 1
    assert ep.provider_chapter_titles["status"] == "completed"
    assert ep.provider_chapter_titles["transcript_key"] == tx_key
    assert ep.provider_chapter_titles["titles"][ids[1]]["short"] == "Shelter cat euthanasia spike"
    assert ep.provider_chapter_titles["titles"][ids[1]]["match"] == "transcript"
    assert not episode_needs_chapter_titles(ep, transcript_fallback=True)


def test_turning_the_tier_off_retires_a_pending_transcript_job(tmp_path, monkeypatch):
    """A transcript job left pending when the flag goes off must not hold the episode forever."""
    from citypods.stages import _chapter_title_rows, _chapter_titles_identity

    storage = LocalStorage(tmp_path, "https://example.test")
    agenda_key = "documents/src/ep-2/agenda.txt"
    p = storage._path(agenda_key)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"1. Call to Order\n")
    ep = Episode(
        uid="ep-2",
        guid="ep-2",
        title="Meeting",
        published=datetime(2026, 12, 1, tzinfo=UTC),
        video_url="https://example.test/ep-2.mp4",
        source_chapters=[
            {"title": "Call to Order", "start": 0.0, "end": 60.0},
            {"title": "Item 3C", "start": 60.0, "end": 180.0},
        ],
        links={"agenda_text_artifact_key": agenda_key},
        transcript_key="transcripts/src/ep-2.vtt",
        transcript_format="vtt",
    )
    chapters, ids = _chapter_title_rows(ep)
    ep.provider_chapter_titles = {
        **_chapter_titles_identity(ep, chapters, ids),
        "locator_version": LOCATOR_VERSION,
        "status": "pending",
        "titles": {
            ids[0]: {"short": "Call to Order", "standard": "Call to Order", "match": "item"},
            ids[1]: {"short": "Item 3C", "standard": "Item 3C", "match": "absent"},
        },
        "abstained": [],
        "failures": {},
        "pending": [
            {"recipe": "r-tx", "model": "zai/glm-5.3-flash", "ids": [ids[1]], "tier": "transcript"}
        ],
        "provider_fallbacks": [],
    }
    monkeypatch.setattr(
        "citypods.provider_chapter_titles.chain_models", lambda: ("zai/glm-5.3-flash",)
    )
    cancelled = []
    monkeypatch.setattr(
        "citypods.stages._cancel_chapter_title_jobs",
        lambda ctx, stats, entries: cancelled.extend(e["recipe"] for e in entries),
    )

    def no_dispatch(storage_arg, jobs):
        raise AssertionError("tier off: nothing may be dispatched")

    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", no_dispatch)
    ctx = StageContext(
        ffmpeg="ffmpeg",
        max_kbps=96,
        dry_run=False,
        storage=storage,
        provider_chapter_titles_enabled=True,
    )
    city = SimpleNamespace(slug="test-city", full_artifact_episodes=100, max_episodes=100)
    ProviderChapterTitlesStage().process(None, city, [ep], ctx)
    state = ep.provider_chapter_titles
    assert cancelled == ["r-tx"]
    assert state["pending"] == [] and state["status"] == "completed"
    assert "transcript_key" not in state


def test_pack_transcript_jobs_bounds_characters_and_chapters():
    from citypods.chapter_title_transcript import pack_transcript_jobs

    chars = {"a": 50_000, "b": 20_000, "c": 5_000, "d": 5_000, "e": 90_000}
    jobs = pack_transcript_jobs(list(chars), chars, max_chapters=10, max_chars=60_000)
    # "b" does not fit beside "a"; "c" and "d" join "b"; the oversized "e" goes alone.
    assert jobs == [["a"], ["b", "c", "d"], ["e"]]
    small = {cid: 10 for cid in "abcde"}
    assert pack_transcript_jobs(list(small), small, max_chapters=2) == [
        ["a", "b"],
        ["c", "d"],
        ["e"],
    ]


def test_a_new_transcript_advances_the_chain_instead_of_retrying(tmp_path, monkeypatch):
    """Settled on transcript K0, then K1 arrives: a model K1 rejected is not asked again."""
    from citypods.stages import _chapter_title_rows, _chapter_titles_identity

    storage = LocalStorage(tmp_path, "https://example.test")
    agenda_key = "documents/src/ep-3/agenda.txt"
    tx_key = "transcripts/src/ep-3-k1.vtt"
    for key, payload in ((agenda_key, b"1. Call to Order\n"), (tx_key, SAMPLE_VTT)):
        p = storage._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(payload)
    ep = Episode(
        uid="ep-3",
        guid="ep-3",
        title="Meeting",
        published=datetime(2026, 12, 1, tzinfo=UTC),
        video_url="https://example.test/ep-3.mp4",
        source_chapters=[
            {"title": "Call to Order", "start": 0.0, "end": 60.0},
            {"title": "Item 3C", "start": 60.0, "end": 180.0},
        ],
        links={"agenda_text_artifact_key": agenda_key},
        transcript_key=tx_key,
        transcript_format="vtt",
    )
    chapters, ids = _chapter_title_rows(ep)
    ep.provider_chapter_titles = {
        **_chapter_titles_identity(ep, chapters, ids),
        "locator_version": LOCATOR_VERSION,
        "status": "completed",
        "transcript_key": "transcripts/src/ep-3-k0.vtt",  # settled on the older transcript
        "titles": {
            ids[0]: {"short": "Call to Order", "standard": "Call to Order", "match": "item"},
            ids[1]: {"short": "Item 3C", "standard": "Item 3C", "match": "absent"},
        },
        "abstained": [],
        "failures": {},
        "pending": [],
        "provider_fallbacks": [],
    }
    chain = ("zai/glm-5.3-flash", "minimaxai/minimax-m3.1-flash")
    monkeypatch.setattr("citypods.provider_chapter_titles.chain_models", lambda: chain)
    asked: list[str] = []

    def reject_everything(storage_arg, jobs):
        out = []
        for job in jobs:
            asked.append(job.inputs["llm_policy"].allowed_models[0])
            answer = {"id": ids[1], "short_title": "Item 3C", "standard_title": "Item 3C"}
            out.append(
                JobResult(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    output=json.dumps({"chapters": [answer]}),
                )
            )
        return out

    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", reject_everything)
    ctx = StageContext(
        ffmpeg="ffmpeg",
        max_kbps=96,
        dry_run=False,
        storage=storage,
        provider_chapter_titles_enabled=True,
        chapter_titles_transcript_fallback=True,
    )
    city = SimpleNamespace(slug="test-city", full_artifact_episodes=100, max_episodes=100)
    for _ in range(3):
        ProviderChapterTitlesStage().process(None, city, [ep], ctx)
    # Each model is asked once for K1; then the tier settles on K1 and stops.
    assert asked == list(chain)
    state = ep.provider_chapter_titles
    assert state["transcript_key"] == tx_key and state["status"] == "completed"
    assert not episode_needs_chapter_titles(ep, transcript_fallback=True)


def test_a_transcript_job_names_the_models_that_may_answer_for_minimax():
    from citypods.provider_chapter_titles import chain_models

    def build(model):
        return build_transcript_title_job(
            episode_uid="ep",
            body="Council",
            published="2026-12-01T00:00:00+00:00",
            transcript_source_hash="tx",
            chapters=[{"title": "Item 3"}],
            excerpts=["The council discussed the Oak Street water main."],
            rows=[("c0", 0)],
            model=model,
        )

    minimax = build("minimaxai/minimax-m3.1-flash")
    allowed = minimax.inputs["llm_policy"].allowed_models
    assert allowed[0] == "minimaxai/minimax-m3.1-flash"
    assert set(allowed) == set(chain_models())
    assert build(chain_models()[0]).inputs["llm_policy"].allowed_models == (chain_models()[0],)


def test_stage_replaces_a_queued_transcript_job_that_names_no_fallback(tmp_path, monkeypatch):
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
        # GLM already failed this chapter, so the replacement is MiniMax's turn.
        "transcript_failures": {ids[1]: [{"model": "zai/glm-5.3-flash"}]},
        "transcript_failures_key": tx_key,
    }
    ep.transcript_key = tx_key
    ep.transcript_format = "vtt"
    old = {
        "recipe": "old-recipe",
        "model": "minimaxai/minimax-m3.1-flash",
        "tier": "transcript",
        "ids": [ids[1]],
        "job_ref": "ref-1",
    }
    ep.provider_chapter_titles["pending"] = [old]
    monkeypatch.setattr(
        "citypods.provider_chapter_titles.chain_models",
        lambda: ("zai/glm-5.3-flash", "minimaxai/minimax-m3.1-flash"),
    )
    cancelled: list[dict] = []
    monkeypatch.setattr(
        "citypods.stages._cancel_chapter_title_jobs",
        lambda _ctx, _stats, entries: cancelled.extend(entries),
    )
    sent: list = []

    def capture(_storage, jobs):
        sent.extend(jobs)
        return [
            JobHandle(task=j.task, recipe_hash=j.recipe_hash, backend="v2", ref="new") for j in jobs
        ]

    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", capture)
    ctx = StageContext(
        ffmpeg="ffmpeg",
        max_kbps=96,
        dry_run=False,
        storage=storage,
        provider_chapter_titles_enabled=True,
        chapter_titles_bundle_meetings=True,
    )
    ctx.chapter_titles_transcript_fallback = True
    city = SimpleNamespace(slug="test-city", full_artifact_episodes=100, max_episodes=100)

    ProviderChapterTitlesStage().process(None, city, [ep], ctx)

    assert cancelled == [old]
    [replacement] = sent
    assert replacement.inputs["llm_policy"].allowed_models == (
        "minimaxai/minimax-m3.1-flash",
        "zai/glm-5.3-flash",
    )
    [entry] = ep.provider_chapter_titles["pending"]
    assert entry["recipe"] != old["recipe"] and entry["fallback"] is True

    ProviderChapterTitlesStage().process(None, city, [ep], ctx)

    assert cancelled == [old]  # the replacement is kept
