"""Stage wiring for the locator split (GH#2651): enqueue parts, default off."""

from __future__ import annotations

from citypods.chapter_locator_split import LOCATOR_SPLIT_ENV
from citypods.compute.base import JobHandle, JobResult
from citypods.stages import ChapterBoundaryLocatorStage
from citypods.storage.local import LocalStorage
from tests.test_stages_chapter_locator import (
    FakeBackend,
    _ctx,
    _make_city,
    _make_episode,
    _put_storage_bytes,
    _shrink_bands,
)


def _long_vtt(cues: int = 200) -> bytes:
    lines = ["WEBVTT", ""]
    for i in range(cues):
        start, end = i * 30, i * 30 + 25
        stamp = lambda t: f"{t // 3600:02d}:{t % 3600 // 60:02d}:{t % 60:02d}.000"  # noqa: E731
        lines += [
            f"{stamp(start)} --> {stamp(end)}",
            f"Cue {i} " + "discussion of the item " * 6,
            "",
        ]
    return "\n".join(lines).encode()


def _setup(tmp_path, monkeypatch, *, cap=2500, enabled=True, max_dispatches=None):
    _shrink_bands(monkeypatch, v4_max=10, cap=cap)
    if enabled:
        monkeypatch.setenv(LOCATOR_SPLIT_ENV, "1")
    else:
        monkeypatch.delenv(LOCATOR_SPLIT_ENV, raising=False)
    storage = LocalStorage(root=tmp_path / "s", url_prefix="https://cdn")
    ep = _make_episode("ep-split")
    _put_storage_bytes(storage, ep.transcript_key, _long_vtt())
    ctx = _ctx(storage)
    if max_dispatches is not None:
        ctx.chapter_locator_max_dispatches = max_dispatches
    return storage, ep, ctx


def _handle(i):
    return JobHandle(task="agenda-chapter-locate", ref=f"r{i}", recipe_hash=f"h{i}", backend="fake")


def test_default_off_still_holds_over_cap(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch, enabled=False)
    backend = FakeBackend(_handle(0))
    ctx.chapter_llm_backend = backend
    before = dict(ep.generated_agenda_candidates)
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    assert stats.defer_reasons == {"locator-over-input-cap": 1}
    assert backend.enqueue_calls == [] and ep.generated_agenda_candidates == before


def test_enabled_enqueues_every_part_with_split_recipes(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    backend = FakeBackend(outcomes=[_handle(i) for i in range(64)])
    backend.enqueue_batch = lambda jobs, _b=backend: (
        _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
    )
    ctx.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    jobs = backend.submitted_jobs
    assert len(jobs) >= 2 and stats.defer_reasons == {"llm-pending": 1}
    assert len({j.recipe_hash for j in jobs}) == len(jobs)
    split = ep.generated_agenda_candidates["locator_split"]
    assert split["parts"] == len(jobs) and split["part_recipes"] == [j.recipe_hash for j in jobs]
    assert split["route_cap_at_split"] == 2500 and split["version"] == "time-window-v1"
    # every part is within the route cap and carries the part note; routing version unchanged
    from citypods.chapter_locator import LOCATOR_ROUTING_VERSION

    for j in jobs:
        assert f"of {len(jobs)}" in j.inputs["messages"][0]["content"]
    assert "locator_routing_version" not in ep.generated_agenda_candidates
    assert LOCATOR_ROUTING_VERSION == "size-split-v1"


def test_producer_cap_sends_leading_parts_only(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch, max_dispatches=1)
    backend = FakeBackend()
    backend.enqueue_batch = lambda jobs, _b=backend: (
        _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
    )
    ctx.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    (job,) = backend.submitted_jobs
    assert stats.defer_reasons == {"producer-cap": 1}
    assert ep.generated_agenda_candidates["locator_split"]["part_recipes"][0] == job.recipe_hash


def test_completed_parts_are_looked_up_not_resent(tmp_path, monkeypatch):
    from citypods.compute.llm_deferred import write_deferred

    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    backend = FakeBackend()
    backend.enqueue_batch = lambda jobs, _b=backend: (
        _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
    )
    ctx.chapter_llm_backend = backend
    ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    recipes = ep.generated_agenda_candidates["locator_split"]["part_recipes"]
    done = [
        JobResult(task="agenda-chapter-locate", output={"anchors": []}, recipe_hash=r)
        for r in recipes
    ]
    for r, result in zip(recipes, done, strict=True):
        write_deferred(storage, r, result)
    backend.submitted_jobs.clear()
    backend.enqueue_batch = lambda jobs, _d=done: list(_d[: len(jobs)])
    ctx2 = _ctx(storage)
    ctx2.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx2)
    assert stats.defer_reasons == {"locator-split-parts-complete": 1}
    assert ctx2.chapter_locator_dispatches_count == 0  # cached parts spend no slot


def test_unplannable_packet_stays_held(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch, cap=20)
    backend = FakeBackend(_handle(0))
    ctx.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    assert stats.defer_reasons == {"locator-over-input-cap": 1}
    assert backend.enqueue_calls == [] and not stats.errors
