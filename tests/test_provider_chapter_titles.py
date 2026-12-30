"""Agenda-grounded provider chapter titles (review/62, GH#2859)."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

import pytest

from citypods import provider_chapter_titles as pct
from citypods.chapters import episode_public_chapters, episode_served_chapters
from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm import (
    LLMDispatchMissingError,
    LLMDispatchTerminalError,
    LLMStructuredOutputError,
)
from citypods.models import City, Episode
from citypods.records import audio_spec_hash, episode_to_record, record_to_episode
from citypods.stages import (
    ProviderChapterTitlesStage,
    StageContext,
    _chapter_title_rows,
    _chapter_titles_identity,
    _is_chapter_title_model_failure,
    episode_needs_chapter_titles,
)
from citypods.storage.local import LocalStorage
from citypods.tags import chapter_id

AGENDA = "\n".join(
    [
        "CITY COUNCIL REGULAR MEETING",
        "1. CALL TO ORDER",
        "2. Consider a contract with Acme Paving for Main Street repairs.",
        "3. Public hearing on the rezoning of 100 Oak Street.",
        "4. ADJOURNMENT",
    ]
)
AGENDA_KEY = "agendas/ep-1.txt"
CHAPTERS = [
    {"start": 0.0, "title": "Item 2"},
    {"start": 120.0, "title": "Item 3"},
    {"start": 300.0, "title": "Item 4"},
]
# A right answer for each chapter, keyed by provider title.
RIGHT = {
    "Item 2": {
        "match": "item",
        "line_start": 3,
        "line_end": 3,
        "evidence_quote": "Consider a contract with Acme Paving for Main Street repairs.",
        "short_title": "Acme Paving street contract",
        "standard_title": "Acme Paving contract for Main Street repairs",
    },
    "Item 3": {
        "match": "item",
        "line_start": 4,
        "line_end": 4,
        "evidence_quote": "Public hearing on the rezoning of 100 Oak Street.",
        "short_title": "100 Oak Street rezoning",
        "standard_title": "Public hearing: rezoning of 100 Oak Street",
    },
    "Item 4": {
        "match": "procedural",
        "line_start": 5,
        "line_end": 5,
        "evidence_quote": "ADJOURNMENT",
        "short_title": "Adjournment",
        "standard_title": "Adjournment",
    },
}
# Another item's titles: the window check rejects "100 Oak Street" for Item 2's window, which
# names no such address (window-first, review/62 §14.15).
WRONG_ITEM = dict(RIGHT["Item 3"])


def _city() -> City:
    return City(
        slug="austin-tx",
        provider="civicplus",
        source={"feed_url": "https://example.com/feed"},
        podcast_title="Austin Council",
        podcast_author="City of Austin",
        podcast_email="test@example.com",
        podcast_description="Austin meeting recordings",
    )


def _episode(uid: str = "ep-1") -> Episode:
    ep = Episode(
        guid=f"guid-{uid}",
        uid=uid,
        title="City Council Regular Meeting",
        published=datetime(2026, 8, 1, tzinfo=UTC),
        video_url="https://example.com/video.mp4",
        media_kind="direct",
        body="City Council",
    )
    ep.source_chapters = [dict(ch) for ch in CHAPTERS]
    ep.links = {"agenda_text_artifact_key": AGENDA_KEY}
    return ep


def _storage(tmp_path, agenda: str = AGENDA) -> LocalStorage:
    storage = LocalStorage(tmp_path / "store", "https://example.com")
    path = storage._path(AGENDA_KEY)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(agenda.encode())
    return storage


def _ctx(storage, **kw) -> StageContext:
    return StageContext(
        storage=storage,
        ffmpeg=None,
        max_kbps=96,
        dry_run=False,
        provider_chapter_titles_enabled=kw.pop("enabled", True),
        **kw,
    )


def _ids_public(ep: Episode) -> list[str]:
    from citypods.stages import _chapter_title_rows

    return _chapter_title_rows(ep)[1]


def _ids(ep: Episode) -> list[str]:
    return [chapter_id(ep, ch, i) for i, ch in enumerate(episode_served_chapters(ep))]


def _reply(answers: dict[str, dict]) -> dict:
    content = json.dumps({"chapters": [{"id": cid, **a} for cid, a in answers.items()]})
    return {"choices": [{"message": {"content": content}}]}


class FakeDispatch:
    """Stands in for `dispatch_job_batch`: each model answers via a callable of (ids, titles)."""

    def __init__(self, answer_by_model):
        self.answer_by_model = answer_by_model
        self.calls: list[tuple[str, list[str]]] = []

    def __call__(self, _backend, jobs):
        out = []
        for job in jobs:
            model = job.inputs["llm_policy"].allowed_models[0]
            user = job.inputs["messages"][1]["content"]
            ids = re.findall(r"^Chapter id: (\S+)$", user, re.M)
            titles = re.findall(r"^Provider title: (.+)$", user, re.M)
            self.calls.append((model, ids))
            answer = self.answer_by_model[model]
            result = answer(ids, titles, job)
            out.append(result)
        return out


def _answers(fn):
    """Build a model reply from a per-title answer function (None drops that chapter)."""

    def answer(ids, titles, job):
        picked = {cid: fn(title) for cid, title in zip(ids, titles, strict=True)}
        return JobResult(
            task=job.task,
            recipe_hash=job.recipe_hash,
            output=_reply({cid: a for cid, a in picked.items() if a is not None}),
            route_id="route-x",
        )

    return answer


@pytest.fixture
def chain(monkeypatch):
    models = ("model-a", "model-b", "model-c")
    monkeypatch.setattr(pct, "chain_models", lambda: models)
    monkeypatch.setattr("citypods.compute.llm_deferred.look_up_deferred", lambda *_a: None)
    monkeypatch.setattr("citypods.stages._chapter_llm_backend", lambda ctx: object())
    return models


def _run(monkeypatch, storage, eps, answer_by_model, **ctx_kw):
    fake = FakeDispatch(answer_by_model)
    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", fake)
    ctx = _ctx(storage, **ctx_kw)
    stats = ProviderChapterTitlesStage().process(None, _city(), eps, ctx)
    return stats, fake


# --- validation --------------------------------------------------------------------------------


def test_right_answers_pass_every_runtime_check():
    for title, cand in RIGHT.items():
        failures, span = pct.runtime_failures(cand, AGENDA, title)
        assert failures == [], title
        assert span == (cand["line_start"], cand["line_end"])


def test_wrong_item_is_caught_only_by_the_locator_cross_check():
    flags, _span = pct.candidate_flags(WRONG_ITEM, AGENDA, "Item 2")
    assert not any(flags[k] for k in pct.HARD_FLAGS)
    failures, _span = pct.runtime_failures(WRONG_ITEM, AGENDA, "Item 2")
    assert failures == ["locator_disagrees"]


def test_no_single_anchor_means_no_item_check():
    # "Item 9" has no agenda line, so an abstention stands on its own checks.
    none = {"match": "none", "short_title": "Item 9", "standard_title": "Item 9"}
    assert pct.locate_expected("Item 9", AGENDA)["status"] == "absent"
    assert pct.runtime_failures(none, AGENDA, "Item 9")[0] == []
    # Where the locator does find one anchor, an abstention is a disagreement.
    assert pct.runtime_failures(none, AGENDA, "Item 2")[0] == ["locator_disagrees"]


def test_hard_flags_and_missing_answers_fail():
    assert pct.runtime_failures(None, AGENDA, "Item 2")[0] == ["missing"]
    invented = dict(RIGHT["Item 2"], standard_title="Acme Paving contract approved")
    assert "invented_outcome" in pct.runtime_failures(invented, AGENDA, "Item 2")[0]
    clipped = dict(RIGHT["Item 2"], standard_title="Acme Paving contract for")
    assert "clipped" in pct.runtime_failures(clipped, AGENDA, "Item 2")[0]
    unverified = dict(RIGHT["Item 2"], evidence_quote="A sentence that is not in the agenda")
    assert "evidence_unverified" in pct.runtime_failures(unverified, AGENDA, "Item 2")[0]


def test_model_failure_classification():
    assert _is_chapter_title_model_failure(LLMStructuredOutputError("bad json"))
    assert _is_chapter_title_model_failure(LLMDispatchTerminalError("provider failed"))
    assert not _is_chapter_title_model_failure(LLMDispatchMissingError("lost"))
    assert not _is_chapter_title_model_failure(TimeoutError("network"))


def test_production_prompt_is_the_frozen_eval_prompt():
    from citypods import chapter_title_window as window
    from scripts import eval_chapter_titles

    assert eval_chapter_titles.SYSTEM_PROMPT is pct.SYSTEM_PROMPT
    assert pct.PROMPT_VERSION == "titles-v1"
    # The lane is window-first (review/62 §14.15): it sends the measured window-v1 prompt.
    assert pct.LANE_PROMPT_VERSION == window.WINDOW_PROMPT_VERSION == "window-v1"
    assert eval_chapter_titles.PROMPTS["window-v1"] is window.WINDOW_PROMPT


def test_the_lane_sends_item_windows_and_never_the_whole_agenda():
    ep = _episode()
    chapters = episode_served_chapters(ep, with_source_index=True)
    rows = list(zip(_ids(ep), range(3), strict=True))[:1]
    job = pct.build_title_job(
        episode_uid="ep-1",
        body="City Council",
        published="2026-08-01",
        agenda_text=AGENDA,
        agenda_source_hash="h",
        chapters=chapters,
        rows=rows,
        model="model-a",
    )
    from citypods.chapter_title_window import CONTRACT, WINDOW_PROMPT

    assert job.inputs["structured_output"] == CONTRACT
    assert job.inputs["messages"][0]["content"] == WINDOW_PROMPT
    user = job.inputs["messages"][1]["content"]
    assert "Acme Paving" in user and "100 Oak Street" not in user


def test_a_chapter_the_agenda_lacks_is_titled_not_abstained():
    ep = _episode()
    chapters = [*episode_served_chapters(ep, with_source_index=True), {"title": "Addendum Item 16"}]
    accepted, abstained, failed = pct.finalize_titles(
        {"x": {"short_title": "Addendum Item 16", "standard_title": "Addendum Item 16"}},
        agenda_text=AGENDA,
        chapters=chapters,
        rows=[("x", 3)],
        model="model-a",
        route_id=None,
        recipe="r",
    )
    assert abstained == [] and failed == {}
    assert accepted["x"]["match"] == "absent" and accepted["x"]["short"] == "Addendum Item 16"
    assert accepted["x"]["prompt_version"] == "window-v1"


def test_recipe_is_pinned_to_the_model_and_the_chapter_text():
    ep = _episode()
    chapters = episode_served_chapters(ep, with_source_index=True)
    rows = list(zip(_ids(ep), range(3), strict=True))
    kw = dict(
        episode_uid="ep-1",
        body="City Council",
        published="2026-08-01",
        agenda_text=AGENDA,
        agenda_source_hash="h",
        chapters=chapters,
        rows=rows,
    )
    a = pct.build_title_job(**kw, model="model-a")
    assert a.inputs["llm_policy"].allowed_models == ("model-a",)
    assert a.inputs["llm_policy"].purpose == "chapter-titles"
    assert a.recipe_hash != pct.build_title_job(**kw, model="model-b").recipe_hash
    edited = [dict(ch) for ch in chapters]
    edited[0]["title"] = "Item 2 (edited)"
    assert a.recipe_hash != pct.build_title_job(**{**kw, "chapters": edited}, model="model-a")


def test_chain_is_the_configured_lane():
    # Re-frozen 2026-12-01 (review/62 §14.9): GLM first, then Nemotron; Particle 1 is gone.
    # GLM is spelled canonically: `z-ai/glm-5.3-flash` was the NVIDIA route's model key until the
    # route declared model_key (2026-11-30), which turned that spelling into an alias.
    assert pct.chain_models() == (
        "zai/glm-5.3-flash",
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
        # Added 2026-12-02 (review/62 §14.18): the window-prompt standby behind Nemotron.
        "minimaxai/minimax-m3.1-flash",
        # Added 2026-12-26 (review/62 §14.33) beside MiniMax, whose route was timing out.
        "deepseek/deepseek-v4.1-flash",
    )


# --- stage ---------------------------------------------------------------------------------------


def test_flag_off_queues_nothing(tmp_path, monkeypatch, chain):
    ep = _episode()
    stats, fake = _run(monkeypatch, _storage(tmp_path), [ep], {}, enabled=False)
    assert fake.calls == [] and ep.provider_chapter_titles == {}
    assert stats.ran == 0


def test_chapters_we_generated_are_titled_by_the_same_lane(tmp_path, monkeypatch, chain):
    """An episode with no provider chapters is titled from its generated chapters (GH#2859)."""
    ep = _episode()
    ep.source_chapters = []
    ep.generated_chapters = [dict(ch, generated=True) for ch in CHAPTERS]
    stage = ProviderChapterTitlesStage()
    ctx = _ctx(_storage(tmp_path))
    assert [item[2] for item in stage.work_items(_city(), [ep], ctx)] == ["ready"]

    stats, fake = _run(
        monkeypatch, _storage(tmp_path), [ep], {"model-a": _answers(lambda t: RIGHT[t])}
    )
    state = ep.provider_chapter_titles
    assert state["status"] == "completed" and len(state["titles"]) == 3
    assert fake.calls == [("model-a", _ids_public(ep))]
    assert not episode_needs_chapter_titles(ep) and stats.ran == 1


def test_a_failed_chapter_goes_to_the_next_model(tmp_path, monkeypatch, chain):
    ep = _episode()
    ids = _ids(ep)
    storage = _storage(tmp_path)
    answers = {
        # model-a answers Item 2 at the wrong agenda line and drops Item 4.
        "model-a": _answers(
            lambda t: WRONG_ITEM if t == "Item 2" else None if t == "Item 4" else RIGHT[t]
        ),
        "model-b": _answers(lambda t: RIGHT[t]),
    }
    stats, fake = _run(monkeypatch, storage, [ep], answers)
    assert fake.calls == [("model-a", ids)]
    state = ep.provider_chapter_titles
    assert set(state["titles"]) == {ids[1]}
    (attempt,) = state["failures"][ids[0]]
    assert attempt["model"] == "model-a" and attempt["reasons"] == ["ungrounded"]
    # review/62 §14.27: the rejected answer is kept with the rejection, never served.
    answer = attempt["answer"]
    assert answer["terms"] == ["100", "Oak"] and answer["window"] == "agenda"
    assert answer["short"] and answer["source_excerpt"]
    # A missing answer has nothing to keep.
    assert state["failures"][ids[2]] == [{"model": "model-a", "reasons": ["missing"]}]
    assert state["status"] == "pending" and state["provider_fallbacks"] == []
    assert episode_needs_chapter_titles(ep)

    stats, fake = _run(monkeypatch, storage, [ep], answers)
    # Only the failed chapters are asked again, and of the next model.
    assert fake.calls == [("model-b", [ids[0], ids[2]])]
    state = ep.provider_chapter_titles
    assert set(state["titles"]) == set(ids)
    assert state["titles"][ids[0]]["model"] == "model-b"
    assert state["titles"][ids[1]]["model"] == "model-a"
    assert state["status"] == "completed"
    assert not episode_needs_chapter_titles(ep)
    assert stats.ran == 1


def test_provider_title_is_kept_only_when_every_model_fails(tmp_path, monkeypatch, chain):
    ep = _episode()
    ids = _ids(ep)
    storage = _storage(tmp_path)
    answers = {
        "model-a": _answers(lambda t: WRONG_ITEM if t == "Item 2" else RIGHT[t]),
        "model-b": _answers(lambda t: WRONG_ITEM),
        "model-c": lambda ids_, titles, job: LLMStructuredOutputError("bad json"),
    }
    for _ in range(3):
        _run(monkeypatch, storage, [ep], answers)
    state = ep.provider_chapter_titles
    assert state["status"] == "completed"
    assert state["provider_fallbacks"] == [ids[0]]
    assert [a["model"] for a in state["failures"][ids[0]]] == list(chain)
    assert state["failures"][ids[0]][-1]["reasons"] == ["LLMStructuredOutputError"]
    served = episode_public_chapters(ep, include_reference_overlays=True)
    assert served[0]["title"] == "Item 2"
    assert served[1]["title"] == RIGHT["Item 3"]["standard_title"]
    # A fourth run asks nobody.
    _stats, fake = _run(monkeypatch, storage, [ep], answers)
    assert fake.calls == []


def test_transient_errors_retry_the_same_model(tmp_path, monkeypatch, chain):
    ep = _episode()
    storage = _storage(tmp_path)
    flaky = {"model-a": lambda ids_, titles, job: TimeoutError("network")}
    stats, _fake = _run(monkeypatch, storage, [ep], flaky)
    state = ep.provider_chapter_titles
    assert state["failures"] == {} and len(state["pending"]) == 1
    assert state["pending"][0]["job_ref"] is None and stats.errors
    recipe = state["pending"][0]["recipe"]
    _stats, fake = _run(monkeypatch, storage, [ep], {"model-a": _answers(lambda t: RIGHT[t])})
    assert [m for m, _ in fake.calls] == ["model-a"]
    assert ep.provider_chapter_titles["status"] == "completed"
    assert recipe  # the resubmitted job is the same recipe (stored result reused on the Worker)


def test_a_queued_handle_stays_pending(tmp_path, monkeypatch, chain):
    ep = _episode()
    storage = _storage(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    stats, _fake = _run(monkeypatch, storage, [ep], {"model-a": queued})
    state = ep.provider_chapter_titles
    assert state["status"] == "pending" and state["pending"][0]["job_ref"] == "job-1"
    assert stats.skipped == 1


def test_a_pending_job_whose_model_left_the_lane_is_retired(tmp_path, monkeypatch, chain):
    """A handle queued under a model the lane has since dropped must not hold the episode.

    The Worker checks the lane only at admission, so that handle is never rejected -- it simply
    waits. Settling needs an empty ``pending``, so without the retirement the episode would wait
    forever and the lane would re-defer it every run.
    """
    ep = _episode()
    storage = _storage(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    _run(monkeypatch, storage, [ep], {"model-a": queued})
    assert ep.provider_chapter_titles["pending"][0]["model"] == "model-a"

    short = ("model-b", "model-c")
    monkeypatch.setattr(pct, "chain_models", lambda: short)
    _stats, fake = _run(monkeypatch, storage, [ep], {"model-b": _answers(lambda t: RIGHT[t])})
    state = ep.provider_chapter_titles
    # The retired entry is dropped and every chapter is asked again of the current chain.
    assert [model for model, _ in fake.calls] == ["model-b"]
    assert "model-a" not in {entry.get("model") for entry in state["pending"]}
    assert state["status"] == "completed" and state["pending"] == []


def test_the_retired_entry_does_not_keep_the_episode_pending(tmp_path, monkeypatch, chain):
    """Settlement on the retirement run must not read the retired entry back in.

    The stale entry was the episode's only pending job and every chapter is already closed, so
    this run submits nothing and settles. Settlement reads the episode's own ``pending`` list: left
    unfiltered it reports a job that no longer exists, the episode stays ``pending`` while
    ``work.consumed()`` says it finished, and the next run repeats the same retirement forever.
    """
    ep = _episode()
    storage = _storage(tmp_path)

    def queued(_ids, _titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    _run(monkeypatch, storage, [ep], {"model-a": queued})
    assert ep.provider_chapter_titles["pending"][0]["model"] == "model-a"
    # Close every chapter without a title, so the retired job is the only thing left to decide.
    ep.provider_chapter_titles["abstained"] = _ids(ep)

    monkeypatch.setattr(pct, "chain_models", lambda: ("model-b",))
    _stats, fake = _run(monkeypatch, storage, [ep], {"model-b": _answers(lambda t: RIGHT[t])})
    state = ep.provider_chapter_titles
    assert fake.calls == []  # nothing left to ask
    assert state["pending"] == []
    assert state["status"] == "completed"


def test_agenda_change_resets_the_state(tmp_path, monkeypatch, chain):
    ep = _episode()
    storage = _storage(tmp_path)
    good = {"model-a": _answers(lambda t: RIGHT[t])}
    _run(monkeypatch, storage, [ep], good)
    assert ep.provider_chapter_titles["status"] == "completed"
    # A provider title edit is a new chapter identity: titled again from scratch.
    ep.source_chapters[1]["title"] = "Item 3"  # unchanged text...
    ep.source_chapters[1]["start"] = 125.0  # ...but a new start is a new chapter id
    assert episode_needs_chapter_titles(ep)
    _stats, fake = _run(monkeypatch, storage, [ep], good)
    assert len(fake.calls) == 1 and len(fake.calls[0][1]) == 3
    # A new agenda is a new (content-addressed) artifact key: it starts over too.
    new_key = "agendas/ep-1.v2.txt"
    path = storage._path(new_key)
    path.write_bytes((AGENDA + "\n").encode())
    ep.links = {"agenda_text_artifact_key": new_key}
    assert episode_needs_chapter_titles(ep)
    _stats, fake = _run(monkeypatch, storage, [ep], good)
    assert len(fake.calls[0][1]) == 3
    state = ep.provider_chapter_titles
    assert state["source_artifact"] == new_key and state["status"] == "completed"
    assert state["source_hash"] == hashlib.sha256((AGENDA + "\n").encode()).hexdigest()


def test_new_bytes_under_the_same_key_discard_earlier_answers(tmp_path, monkeypatch, chain):
    ep = _episode()
    storage = _storage(tmp_path)
    half = {"model-a": _answers(lambda t: WRONG_ITEM if t == "Item 2" else RIGHT[t])}
    _run(monkeypatch, storage, [ep], half)
    assert len(ep.provider_chapter_titles["titles"]) == 2
    _storage(tmp_path, AGENDA + "\n")
    _stats, fake = _run(monkeypatch, storage, [ep], {"model-a": _answers(lambda t: RIGHT[t])})
    assert fake.calls[0][0] == "model-a" and len(fake.calls[0][1]) == 3
    assert ep.provider_chapter_titles["failures"] == {}


def test_dispatch_cap_defers(tmp_path, monkeypatch, chain):
    ep = _episode()
    stats, fake = _run(
        monkeypatch,
        _storage(tmp_path),
        [ep],
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_max_dispatches=0,
    )
    assert fake.calls == [] and stats.skipped == 1


# --- reversibility (review/62 §9) ---------------------------------------------------------------


def _titled_episode() -> Episode:
    ep = _episode()
    ids = _ids(ep)
    ep.provider_chapter_titles = {
        "titles": {
            ids[0]: {"standard": "Acme Paving contract", "short": "Acme"},
            ids[1]: {"standard": "Oak Street rezoning", "short": "Oak"},
        },
        "abstained": [],
        "failures": {ids[2]: [{"model": "m", "reasons": ["missing"]}]},
        "status": "completed",
        "source_artifact": AGENDA_KEY,
    }
    return ep


def test_flag_off_feed_and_page_are_byte_identical():
    from citypods.feeds import chapters_json
    from citypods.records import feed_content_hash
    from citypods.site import render_meeting_page

    plain, titled = _episode(), _titled_episode()
    assert chapters_json(titled) == chapters_json(plain)
    assert feed_content_hash([titled], "fp") == feed_content_hash([plain], "fp")
    city = _city()
    assert render_meeting_page(city, titled, "https://x") == render_meeting_page(
        city, plain, "https://x"
    )
    assert chapters_json(titled, include_reference_overlays=True) != chapters_json(plain)
    assert feed_content_hash([titled], "fp", include_reference_overlays=True) != (
        feed_content_hash([plain], "fp")
    )


def test_audio_never_sees_the_titles():
    plain, titled = _episode(), _titled_episode()
    assert audio_spec_hash(titled, max_kbps=96) == audio_spec_hash(plain, max_kbps=96)
    assert episode_served_chapters(titled) == episode_served_chapters(plain)


def test_deleting_the_block_restores_provider_titles():
    ep = record_to_episode(episode_to_record(_titled_episode()))
    assert ep.provider_chapter_titles["titles"]
    ep.provider_chapter_titles = {}
    served = episode_public_chapters(ep, include_reference_overlays=True)
    assert [ch["title"] for ch in served] == [ch["title"] for ch in CHAPTERS]


def test_overlay_changes_only_titles_and_skips_untitled_chapters():
    ep = _titled_episode()
    base = episode_public_chapters(ep)
    served = episode_public_chapters(ep, include_reference_overlays=True)
    assert [ch["start"] for ch in served] == [ch["start"] for ch in base]
    assert [chapter_id(ep, ch, i) for i, ch in enumerate(served)] == _ids(ep)
    assert [ch["title"] for ch in served] == [
        "Acme Paving contract",
        "Oak Street rezoning",
        "Item 4",
    ]
    assert served[0]["_provider_title"] == "Item 2" and "_provider_title" not in served[2]


def test_titles_win_over_the_reference_overlay():
    ep = _titled_episode()
    ids = _ids(ep)
    ep.reference_chapter_overlays = {ids[0]: "Item 2 · Contract", ids[2]: "Item 4 · Adjournment"}
    served = episode_public_chapters(ep, include_reference_overlays=True)
    assert served[0]["title"] == "Acme Paving contract"
    assert served[2]["title"] == "Item 4 · Adjournment"


def test_record_round_trip():
    ep = _titled_episode()
    restored = record_to_episode(episode_to_record(ep))
    assert restored.provider_chapter_titles == ep.provider_chapter_titles
    assert "provider_chapter_titles" not in episode_to_record(_episode()) or (
        episode_to_record(_episode())["provider_chapter_titles"] is None
    )


def test_titles_for_an_older_agenda_are_not_served():
    from citypods.feeds import chapters_json

    ep = _titled_episode()
    assert episode_public_chapters(ep, include_reference_overlays=True)[0]["title"] == (
        "Acme Paving contract"
    )
    ep.links = {"agenda_text_artifact_key": "agendas/ep-1.v2.txt"}
    served = episode_public_chapters(ep, include_reference_overlays=True)
    assert [ch["title"] for ch in served] == [ch["title"] for ch in CHAPTERS]
    assert chapters_json(ep, include_reference_overlays=True) == chapters_json(_episode())


# --- held-back work (review fixes) --------------------------------------------------------------


def _stored(monkeypatch, results: dict):
    """Make `look_up_deferred` return a stored result for the given recipes."""
    monkeypatch.setattr(
        "citypods.compute.llm_deferred.look_up_deferred", lambda _s, recipe: results.get(recipe)
    )


def test_a_capped_group_does_not_hide_a_stored_result(tmp_path, monkeypatch, chain):
    ep = _episode()
    ids = _ids(ep)
    storage = _storage(tmp_path)
    # First run: model-a titles Item 3 only; Items 2 and 4 fail and move to model-b.
    first = {"model-a": _answers(lambda t: RIGHT[t] if t == "Item 3" else WRONG_ITEM)}
    _run(monkeypatch, storage, [ep], first)
    # Rebuild the model-b job the stage will send and store its result, as the Worker would.
    chapters = episode_served_chapters(ep, with_source_index=True)
    job = pct.build_title_job(
        episode_uid="ep-1",
        body="City Council",
        published=ep.published.isoformat(),
        agenda_text=AGENDA,
        agenda_source_hash=ep.provider_chapter_titles["source_hash"],
        chapters=chapters,
        rows=[(ids[0], 0), (ids[2], 2)],
        model="model-b",
    )
    stored = _answers(lambda t: RIGHT[t])([ids[0], ids[2]], ["Item 2", "Item 4"], job)
    _stored(monkeypatch, {job.recipe_hash: stored})
    stats, fake = _run(
        monkeypatch,
        storage,
        [ep],
        {"model-b": lambda *_a: stored},
        chapter_titles_max_dispatches=0,
    )
    # The cap blocks only new submissions: the stored result is still applied.
    assert fake.calls == [("model-b", [ids[0], ids[2]])]
    assert ep.provider_chapter_titles["status"] == "completed"
    assert stats.skipped == 0


def test_a_stop_still_applies_stored_results(tmp_path, monkeypatch, chain):
    ep = _episode()
    storage = _storage(tmp_path)
    stats, fake = _run(
        monkeypatch, storage, [ep], {"model-a": _answers(lambda t: RIGHT[t])}, stop=lambda: True
    )
    # Nothing was stored, so the stop holds the new job back.
    assert fake.calls == [] and stats.skipped == 1
    assert stats.defer_reasons.get("stop-signal") == 1
    # Once the Worker has stored that job's result, a stopped run still applies it.
    ids = _ids(ep)
    job = pct.build_title_job(
        episode_uid="ep-1",
        body="City Council",
        published=ep.published.isoformat(),
        agenda_text=AGENDA,
        agenda_source_hash=hashlib.sha256(AGENDA.encode()).hexdigest(),
        chapters=episode_served_chapters(ep, with_source_index=True),
        rows=list(zip(ids, range(3), strict=True)),
        model="model-a",
    )
    stored = _answers(lambda t: RIGHT[t])(ids, [c["title"] for c in CHAPTERS], job)
    _stored(monkeypatch, {job.recipe_hash: stored})
    _stats, fake = _run(
        monkeypatch, storage, [ep], {"model-a": lambda *_a: stored}, stop=lambda: True
    )
    assert len(fake.calls) == 1
    assert ep.provider_chapter_titles["status"] == "completed"


def test_a_rebuilt_recipe_retires_the_stale_pending_entry(tmp_path, monkeypatch, chain):
    ep = _episode()
    ids = _ids(ep)
    storage = _storage(tmp_path)
    flaky = {"model-a": lambda *_a: TimeoutError("network")}
    _run(monkeypatch, storage, [ep], flaky)
    stale = ep.provider_chapter_titles["pending"][0]["recipe"]
    ep.body = "City Council (corrected)"
    _stats, fake = _run(monkeypatch, storage, [ep], {"model-a": _answers(lambda t: RIGHT[t])})
    assert fake.calls == [("model-a", ids)]
    state = ep.provider_chapter_titles
    assert state["pending"] == [] and state["status"] == "completed"
    assert all(entry["recipe"] != stale for entry in state["pending"])


def test_a_failed_batch_releases_its_reservations(tmp_path, monkeypatch, chain):
    ep = _episode()

    def boom(_backend, _jobs):
        raise RuntimeError("bad LLM_MODE")

    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", boom)
    ctx = _ctx(_storage(tmp_path), chapter_titles_max_dispatches=1)
    with pytest.raises(RuntimeError):
        ProviderChapterTitlesStage().process(None, _city(), [ep], ctx)
    assert ctx.chapter_titles_dispatches_reserved == 0
    assert ctx.reserve_chapter_titles_dispatch()


def test_evidence_check_treats_typographic_dashes_as_hyphens():
    # review/62 §14.5: Austin agendas write "Action ‐ Truck" (U+2010 between no-break spaces);
    # models quote it with "-". The quote is still verbatim and must verify.
    agenda = "3. ITEMS\na. Discussion\xa0and\xa0Action\xa0‐\xa0Election of Officers\n4. ADJOURN"
    cand = {
        "match": "item",
        "line_start": 2,
        "line_end": 2,
        "evidence_quote": "a. Discussion and Action - Election of Officers",
        "short_title": "Election of Officers",
        "standard_title": "Election of commission officers",
    }
    flags, span = pct.candidate_flags(cand, agenda, "Item 3A")
    assert not flags["evidence_unverified"] and span == (2, 2)
    failures, _ = pct.runtime_failures(cand, agenda, "Item 3A")
    assert failures == []
    paraphrase = {**cand, "evidence_quote": "Discussion - Officer Elections"}
    assert pct.candidate_flags(paraphrase, agenda, "Item 3A")[0]["evidence_unverified"]


def test_fallback_short_title_is_title_cased_and_clipped_to_45():
    # review/62 §14.19: served only for a chapter every model failed.
    assert pct.fallback_short_title("call to order") == "Call to Order"
    assert pct.fallback_short_title("Item 2") == "Item 2"
    assert (
        pct.fallback_short_title("ZC-11-061: rezoning of 100 oak st. from SF-1 to PD")
        == "ZC-11-061: Rezoning of 100 Oak St. from SF-1\u2026"
    )
    # Shouting is read as capitals, keeping only the common acronyms.
    assert pct.title_case("ORDINANCE ADOPTING THE FY 2027 BUDGET") == (
        "Ordinance Adopting the FY 2027 Budget"
    )
    assert pct.title_case("ZC-11-061 REZONING OF 100 OAK STREET") == (
        "ZC-11-061 Rezoning of 100 Oak Street"
    )
    assert pct.title_case("Consider a PID levy for McCoy Ranch") == (
        "Consider a PID Levy for McCoy Ranch"
    )
    long = pct.fallback_short_title(
        "Discussion and action on the purchase of two ambulances for the EMS department"
    )
    assert long == "Discussion and Action on the Purchase of Two\u2026" and len(long) == 45
    assert len(pct.fallback_short_title("x" * 45)) == 45


def test_fallback_keeps_item_labels_and_cuts_at_a_word():
    # review/62 §14.28: 604 production fallbacks were lettered items, served as "Item a".
    assert pct.fallback_short_title("Item A") == "Item A"
    assert pct.fallback_short_title("Item IV-A") == "Item IV-A"
    assert pct.fallback_short_title("Item A (Part 2 of 2)") == "Item A (Part 2 of 2)"
    # The article is still lower case, in a shouted title or a Title Case one.
    assert pct.title_case("APPROVAL OF A CONTRACT") == "Approval of a Contract"
    assert pct.title_case("Approve A Resolution for Plan B") == "Approve a Resolution for Plan B"
    # A long title loses its agenda marker and is cut between words, not after "of".
    assert pct.fallback_short_title(
        "2. Discussion and Recommendation of Austin Water Capital Improvement Program"
    ) == ("Discussion and Recommendation of Austin\u2026")
    cut = pct.fallback_short_title(
        "2. Staff briefing by Director Gail McCant regarding updates related to oversight"
    )
    assert cut == "Staff Briefing by Director Gail McCant\u2026"
    assert pct.fallback_short_title(
        "6. B. Approval of award of RFP 02-16-2332 for janitorial services"
    ) == ("Approval of Award of RFP 02-16-2332\u2026")
    # A short numbered title keeps its marker: it fits as it is.
    assert pct.fallback_short_title("2. Public Comment") == "2. Public Comment"


def test_a_capital_a_ending_a_title_is_a_label_not_a_cut():
    from citypods.chapter_title_window import window_failures

    window = "IV. NEW BUSINESS\nA. Election of officers"
    assert "clipped" not in window_failures(
        {"short_title": "Item IV-A", "standard_title": "Item IV-A"}, window, "Item IV-A"
    )
    assert "clipped" in window_failures(
        {"short_title": "Purchase of a", "standard_title": "Purchase of a"}, window, "Item IV-A"
    )


# --- bundled meetings (review/62 §14.21) --------------------------------------------------------


def _two_meetings(tmp_path):
    return [_episode("ep-1"), _episode("ep-2")], _storage(tmp_path)


def test_flag_off_sends_one_job_per_meeting(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)
    _stats, fake = _run(monkeypatch, storage, eps, {"model-a": _answers(lambda t: RIGHT[t])})
    assert len(fake.calls) == 2


def test_bundling_sends_several_meetings_in_one_job(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)
    stats, fake = _run(
        monkeypatch,
        storage,
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
    )
    assert len(fake.calls) == 1
    model, sent = fake.calls[0]
    assert model == "model-a"
    assert {i.split("|")[0] for i in sent} == {"ep-1", "ep-2"}
    assert len(sent) == len(_ids(eps[0])) + len(_ids(eps[1]))
    for ep in eps:
        state = ep.provider_chapter_titles
        assert state["status"] == "completed" and set(state["titles"]) == set(_ids(ep))
        assert {t["recipe"] for t in state["titles"].values()} == {
            next(iter(eps[0].provider_chapter_titles["titles"].values()))["recipe"]
        }
    assert stats.quality_counts["bundled-jobs"] == 1
    assert stats.quality_counts["bundled-meetings"] == 2


def test_a_meeting_alone_is_not_bundled(tmp_path, monkeypatch, chain):
    ep = _episode()
    _stats, fake = _run(
        monkeypatch,
        _storage(tmp_path),
        [ep],
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
    )
    assert fake.calls == [("model-a", _ids(ep))]


def test_a_chapter_a_bundle_leaves_out_goes_to_the_next_model(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)
    answers = {
        # model-a drops Item 4 everywhere; model-b answers whatever it is asked.
        "model-a": _answers(lambda t: None if t == "Item 4" else RIGHT[t]),
        "model-b": _answers(lambda t: RIGHT[t]),
    }
    _run(monkeypatch, storage, eps, answers, chapter_titles_bundle_meetings=True)
    for ep in eps:
        ids = _ids(ep)
        state = ep.provider_chapter_titles
        assert ids[2] not in state["titles"] and state["failures"][ids[2]][0]["reasons"] == [
            "missing"
        ]
    _stats, fake = _run(monkeypatch, storage, eps, answers, chapter_titles_bundle_meetings=True)
    assert [m for m, _ in fake.calls] == ["model-b"]
    assert all(ep.provider_chapter_titles["status"] == "completed" for ep in eps)


def test_a_queued_bundle_is_followed_then_applied_from_its_stored_answer(
    tmp_path, monkeypatch, chain
):
    eps, storage = _two_meetings(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    _run(monkeypatch, storage, eps, {"model-a": queued}, chapter_titles_bundle_meetings=True)
    recipes = {p["recipe"] for ep in eps for p in ep.provider_chapter_titles["pending"]}
    assert len(recipes) == 1 and all(
        p["bundle"] for ep in eps for p in ep.provider_chapter_titles["pending"]
    )
    (recipe,) = recipes

    # Still queued: nothing is sent and both meetings keep waiting on the one job.
    handle = JobHandle(task="agenda-item-extract", recipe_hash=recipe, backend="v2", ref="job-1")
    monkeypatch.setattr("citypods.compute.llm_deferred.look_up_deferred", lambda *_a: handle)
    _stats, fake = _run(monkeypatch, storage, eps, {}, chapter_titles_bundle_meetings=True)
    assert fake.calls == []
    assert all(ep.provider_chapter_titles["status"] == "pending" for ep in eps)

    # Completed: the stored answer is applied to each meeting with no new request.
    ids_all = [f"{ep.uid}|{cid}" for ep in eps for cid in _ids(ep)]
    titles_all = [ch["title"] for _ in eps for ch in CHAPTERS]
    done = _answers(lambda t: RIGHT[t])(ids_all, titles_all, handle)
    monkeypatch.setattr("citypods.compute.llm_deferred.look_up_deferred", lambda *_a: done)
    _stats, fake = _run(monkeypatch, storage, eps, {}, chapter_titles_bundle_meetings=True)
    assert fake.calls == []
    for ep in eps:
        state = ep.provider_chapter_titles
        assert state["pending"] == [] and state["status"] == "completed"
        assert set(state["titles"]) == set(_ids(ep))


def test_a_bundle_whose_record_is_gone_is_asked_again(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    _run(monkeypatch, storage, eps, {"model-a": queued}, chapter_titles_bundle_meetings=True)
    # The registry lost the record (chain fixture: look_up_deferred returns None).
    _stats, fake = _run(
        monkeypatch,
        storage,
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
    )
    assert len(fake.calls) == 1 and len(fake.calls[0][1]) == sum(len(_ids(e)) for e in eps)
    assert all(ep.provider_chapter_titles["status"] == "completed" for ep in eps)


def test_a_stored_bundle_answer_waits_when_the_agenda_cannot_be_read(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    _run(monkeypatch, storage, eps, {"model-a": queued}, chapter_titles_bundle_meetings=True)
    ids_all = [f"{ep.uid}|{cid}" for ep in eps for cid in _ids(ep)]
    titles_all = [ch["title"] for _ in eps for ch in CHAPTERS]
    handle = JobHandle(task="agenda-item-extract", recipe_hash="x", backend="v2", ref="job-1")
    done = _answers(lambda t: RIGHT[t])(ids_all, titles_all, handle)
    monkeypatch.setattr("citypods.compute.llm_deferred.look_up_deferred", lambda *_a: done)
    storage._path(AGENDA_KEY).unlink()  # the artifact key is still on the episode, the bytes gone

    stats, fake = _run(monkeypatch, storage, eps, {}, chapter_titles_bundle_meetings=True)

    assert fake.calls == [] and stats.errors == []
    for ep in eps:
        state = ep.provider_chapter_titles
        assert state["pending"] and state["pending"][0]["bundle"] and not state["titles"]


def test_a_meeting_folded_into_a_bundle_leaves_no_stale_pending_entry(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    # Run 1 queues each meeting as its own job (flag off); the records are then lost.
    _run(monkeypatch, storage, eps, {"model-a": queued})
    singles = {ep.uid: ep.provider_chapter_titles["pending"][0]["recipe"] for ep in eps}
    assert len(set(singles.values())) == 2

    # Run 2 bundles them: the single-meeting recipes must not stay pending beside the bundle's.
    _run(
        monkeypatch,
        storage,
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
    )
    for ep in eps:
        state = ep.provider_chapter_titles
        assert state["pending"] == [] and state["status"] == "completed"


def test_one_meeting_going_stale_does_not_cancel_a_shared_bundle(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)

    def queued(ids_, titles, job):
        return JobHandle(task=job.task, recipe_hash=job.recipe_hash, backend="v2", ref="job-1")

    _run(monkeypatch, storage, eps, {"model-a": queued}, chapter_titles_bundle_meetings=True)
    cancelled: list[list[str]] = []
    monkeypatch.setattr(
        "citypods.stages._cancel_chapter_fallbacks",
        lambda _ctx, _stats, entries: cancelled.append([e["recipe"] for e in entries]),
    )
    # The agenda bytes change under the same key: the meetings reset, but a bundle other
    # meetings may still wait on is never cancelled from here.
    storage._path(AGENDA_KEY).write_bytes(AGENDA.encode() + b"\n99. Added item\n")
    monkeypatch.setattr(
        "citypods.compute.llm_deferred.look_up_deferred",
        lambda *_a: JobHandle(task="t", recipe_hash="r", backend="v2", ref="job-1"),
    )
    _run(monkeypatch, storage, eps, {"model-a": queued}, chapter_titles_bundle_meetings=True)
    assert all(not recipes for recipes in cancelled)


# --- generated chapters: located by the agenda line they were placed on (review/62 §13.8) ---

EVIDENCE_AGENDA = "\n".join(
    [
        "CALL TO ORDER",
        "I. Announcements",
        "II. Chair Remarks",
        "   Chair Remarks: Grissom welcomed everyone to the first meeting",
        "XII. Adjourn",
        "   Adjournment: Motion to adjourn was made by Gant",
    ]
)


def test_a_generated_chapter_is_located_by_its_evidence_line_not_its_title():
    chapter = {"title": "Adjourn", "evidence_text": "XII. Adjourn", "generated": True}
    # The title alone lands on the minutes line below the item, or on nothing.
    assert pct.locate_chapter(chapter, EVIDENCE_AGENDA) == {"status": "located", "anchor": 5}
    chair = {"title": "Chair Remarks", "evidence_text": "II. Chair Remarks"}
    assert pct.locate_chapter(chair, EVIDENCE_AGENDA) == {"status": "located", "anchor": 3}


def test_evidence_that_is_missing_short_or_unmatched_falls_back_to_the_title():
    agenda = "1. Item One\n2. Item Two"
    title_only = pct.locate_expected("Item Two", agenda)
    for evidence in (None, "", "ab", "not in the agenda at all"):
        chapter = {"title": "Item Two", "evidence_text": evidence}
        assert pct.locate_chapter(chapter, agenda) == title_only


def test_repeated_evidence_is_narrowed_by_its_following_lines_then_left_ambiguous():
    agenda = "A. Public Comment\n  first block\nB. Public Comment\n  second block"
    one = {"title": "Public Comment", "evidence_text": "B. Public Comment\nsecond block"}
    assert pct.locate_chapter(one, agenda) == {"status": "located", "anchor": 3}
    unmarked = {"title": "Public Comment", "evidence_text": "Public Comment\nsecond block"}
    assert pct.locate_chapter(unmarked, agenda) == {"status": "located", "anchor": 3}
    two = {"title": "Public Comment", "evidence_text": "Public Comment"}
    assert pct.locate_evidence("Public Comment", agenda)["status"] == "ambiguous"
    assert pct.locate_chapter(two, agenda)["status"] == "ambiguous"


def test_provider_chapters_without_evidence_are_located_as_before():
    ep = _episode()
    assert pct.locate_chapter(ep.source_chapters[0], AGENDA) == pct.locate_expected(
        "Item 2", AGENDA
    )


def test_an_exact_evidence_line_beats_a_longer_line_that_starts_with_it():
    agenda = "1. Budget\n2. Budget amendment"
    assert pct.locate_evidence("Budget amendment", agenda) == {"status": "located", "anchor": 2}
    assert pct.locate_evidence("Budget", agenda) == {"status": "located", "anchor": 1}


def test_corrected_evidence_is_a_new_chapter_list_but_provider_hashes_are_unchanged():
    base = [{"title": "Oak", "start": 1.0}]
    ids = ["c1"]
    plain = pct.chapters_hash(base, ids)
    assert plain == pct.chapters_hash([dict(base[0])], ids)
    with_oak = pct.chapters_hash([{**base[0], "evidence_text": "5. Oak Street"}], ids)
    with_pine = pct.chapters_hash([{**base[0], "evidence_text": "5. Pine Street"}], ids)
    assert len({plain, with_oak, with_pine}) == 3


# --- chunks and checkpoints (a killed run keeps what it persisted) ---------------------------


def _many(n: int) -> list[Episode]:
    eps = []
    for i in range(n):
        ep = _episode(f"ep-{i}")
        ep.published = datetime(2026, 8, 1 + i, tzinfo=UTC)
        eps.append(ep)
    return eps


def test_the_stage_works_in_chunks_and_reports_progress_between_them(tmp_path, monkeypatch, chain):
    monkeypatch.setattr("citypods.stages.CHAPTER_TITLES_CHUNK", 2)
    eps = _many(5)
    ticks: list[int] = []
    stats, fake = _run(
        monkeypatch,
        _storage(tmp_path),
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        progress=lambda: ticks.append(1),
    )
    assert len(ticks) == 3  # chunks of 2, 2 and 1
    assert all(ep.provider_chapter_titles["status"] == "completed" for ep in eps)
    assert stats.ran == 5


def test_a_stop_between_chunks_defers_the_rest_without_failing_them(tmp_path, monkeypatch, chain):
    monkeypatch.setattr("citypods.stages.CHAPTER_TITLES_CHUNK", 2)
    eps = _many(5)
    ticks: list[int] = []
    stats, _fake = _run(
        monkeypatch,
        _storage(tmp_path),
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        progress=lambda: ticks.append(1),
        stop=lambda: bool(ticks),
    )
    done = sorted(ep.uid for ep in eps if ep.provider_chapter_titles)
    # Newest first: the two newest meetings were titled, the other three wait for the next run.
    assert done == ["ep-3", "ep-4"]
    assert stats.defer_reasons.get("stop-signal") == 3 and not stats.errors


# --- early exit and prefetch (the lane's time goes to storage reads) --------------------------


def _count_reads(monkeypatch):
    import citypods.stages as stages

    reads: list[str] = []
    real = stages._read_storage_bytes

    def counting(storage, key):
        reads.append(key)
        return real(storage, key)

    monkeypatch.setattr(stages, "_read_storage_bytes", counting)
    return reads


def test_a_spent_cap_skips_meetings_without_reading_their_agendas(tmp_path, monkeypatch, chain):
    monkeypatch.setattr("citypods.stages.CHAPTER_TITLES_CHUNK", 1)
    eps = _many(6)
    reads = _count_reads(monkeypatch)
    stats, fake = _run(
        monkeypatch,
        _storage(tmp_path),
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_max_dispatches=2,
    )
    # Newest first: the two newest meetings use the cap; the rest are held back unread.
    assert sorted(ep.uid for ep in eps if ep.provider_chapter_titles) == ["ep-4", "ep-5"]
    assert len(reads) == 2 and len(fake.calls) == 2
    assert stats.defer_reasons.get("producer-cap") == 4 and not stats.errors


def test_bundled_dispatch_cap_meters_worker_requests_not_meetings(tmp_path, monkeypatch, chain):
    from citypods import chapter_title_window as ctw

    real_pack = ctw.pack_bundles
    # Each meeting in _many has 3 chapters; max 6 chapters packs 2 meetings per request.
    monkeypatch.setattr(ctw, "pack_bundles", lambda sizes, **kw: real_pack(sizes, max_chapters=6))
    eps = _many(5)
    stats, fake = _run(
        monkeypatch,
        _storage(tmp_path),
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
        chapter_titles_max_dispatches=2,
    )
    # Two Worker requests carry four meetings; the fifth (third unit) is held back by the cap.
    assert len(fake.calls) == 2
    assert sorted(ep.uid for ep in eps if (ep.provider_chapter_titles or {}).get("status")) == [
        "ep-1",
        "ep-2",
        "ep-3",
        "ep-4",
    ]
    assert stats.quality_counts["bundled-jobs"] == 2
    assert stats.quality_counts["bundled-meetings"] == 4
    assert stats.defer_reasons.get("producer-cap") == 1 and not stats.errors


def test_a_failed_bundled_batch_releases_one_reservation_per_request(tmp_path, monkeypatch, chain):
    eps, storage = _two_meetings(tmp_path)

    def boom(_backend, _jobs):
        raise RuntimeError("bad LLM_MODE")

    monkeypatch.setattr("citypods.compute.llm.dispatch_job_batch", boom)
    ctx = _ctx(storage, chapter_titles_max_dispatches=1, chapter_titles_bundle_meetings=True)
    with pytest.raises(RuntimeError):
        ProviderChapterTitlesStage().process(None, _city(), eps, ctx)
    assert ctx.chapter_titles_dispatches_reserved == 0
    assert ctx.reserve_chapter_titles_dispatch()


def test_held_back_bundled_resubmit_keeps_its_pending_entry(tmp_path, monkeypatch, chain):
    from citypods import chapter_title_window as ctw

    real_pack = ctw.pack_bundles
    monkeypatch.setattr(ctw, "pack_bundles", lambda sizes, **kw: real_pack(sizes, max_chapters=6))
    eps = _many(4)
    storage = _storage(tmp_path)
    # Seed pending entries on all four meetings first, then mark only their recipes as resubmit.
    flaky = {"model-a": lambda *_a: TimeoutError("transient")}
    _run(monkeypatch, storage, eps, flaky, chapter_titles_bundle_meetings=False)
    monkeypatch.setattr("citypods.compute.llm_deferred.look_up_deferred", lambda *_a: None)
    stats, fake = _run(
        monkeypatch,
        storage,
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
        chapter_titles_max_dispatches=1,
    )
    assert len(fake.calls) == 1
    assert eps[0].provider_chapter_titles["pending"]
    assert eps[1].provider_chapter_titles["pending"]
    assert stats.defer_reasons.get("producer-cap") == 2


def test_bundled_admission_preserves_newest_first_order_across_models(tmp_path, monkeypatch, chain):
    from citypods import chapter_title_window as ctw

    real_pack = ctw.pack_bundles
    # Max 6 chapters packs at most two 3-chapter meetings per request on the same model.
    monkeypatch.setattr(ctw, "pack_bundles", lambda sizes, **kw: real_pack(sizes, max_chapters=6))
    # Newest-first order in process(): ep-3 (A1), ep-2 (B2 on model-b), ep-1 (A3), ep-0 (A4).
    eps = _many(4)
    storage = _storage(tmp_path)
    # Fail model-a on ep-2 so only ep-2 moves to model-b while the rest stay on model-a.
    _run(monkeypatch, storage, [eps[2]], {"model-a": _answers(lambda _t: None)})
    stats, fake = _run(
        monkeypatch,
        storage,
        eps,
        {"model-a": _answers(lambda t: RIGHT[t]), "model-b": _answers(lambda t: RIGHT[t])},
        chapter_titles_bundle_meetings=True,
        chapter_titles_max_dispatches=2,
    )
    # Request 1 carries [ep-3, ep-1] (earliest member ep-3); Request 2 must admit ep-2 (model-b)
    # ahead of older ep-0 (model-a).
    assert [model for model, _ in fake.calls] == ["model-a", "model-b"]
    assert eps[2].provider_chapter_titles["status"] == "completed"
    assert not (eps[0].provider_chapter_titles or {}).get("status")
    assert stats.defer_reasons.get("producer-cap") == 1


def test_the_prefetch_gives_the_same_result_as_reading_serially(tmp_path, monkeypatch, chain):
    eps = _many(8)
    stats, fake = _run(
        monkeypatch,
        _storage(tmp_path),
        eps,
        {"model-a": _answers(lambda t: RIGHT[t])},
    )
    assert stats.ran == 8 and not stats.errors
    assert all(ep.provider_chapter_titles["status"] == "completed" for ep in eps)


def test_prefetch_forgets_unused_reads_when_the_next_chunk_starts(tmp_path, monkeypatch, chain):
    from citypods.stages import _ChapterTitlesPrefetch

    prefetch = _ChapterTitlesPrefetch(_ctx(_storage(tmp_path)))
    try:
        first, second = _many(2)
        prefetch.start([first])  # its read is never claimed: the meeting needed no agenda
        prefetch.start([second])
        prefetch.reached(second.uid)  # must not trip over the first chunk's meeting
        assert prefetch.agenda(second.uid, second.links["agenda_text_artifact_key"]) is not None
    finally:
        prefetch.close()


def test_locate_expected_handles_dotted_subsection_markers():
    from citypods.provider_chapter_titles import locate_expected

    split_agenda = (
        "6.\n"
        "CONSIDERATION OF MINUTES\n"
        "6.1.\n"
        "April 8, 2025, Afternoon Meeting\n"
        "6.2.\n"
        "April 8, 2025, Evening Meeting\n"
    )
    hit = locate_expected("6.1. April 8, 2025, Afternoon Meeting", split_agenda)
    assert hit == {"status": "located", "anchor": 4}

    inline_agenda = (
        "4.\n"
        "MUNICIPAL POLICY\n"
        "4.8. Municipal Policy Update on Downtown Transit\n"
        "3.a. Foo Bar Item\n"
        "Budget is $10.5 million for FY26.\n"
    )
    inline_hit = locate_expected("4.8. Municipal Policy Update on Downtown Transit", inline_agenda)
    assert inline_hit == {"status": "located", "anchor": 3}

    letter_hit = locate_expected("3.a. Foo Bar Item", inline_agenda)
    assert letter_hit == {"status": "located", "anchor": 4}

    assert locate_expected("10.5 million", inline_agenda) == {"status": "located", "anchor": 5}
    assert locate_expected("6.1. Unrelated Missing Item", split_agenda)["status"] == "absent"

    lookalike = (
        "6.1. Consideration and Approval of FY 2024 Budget Adjustment\n"
        "for Parks\n"
        "6.2. Consideration and Approval of FY 2024 Budget Adjustment\n"
        "for Streets\n"
    )
    assert locate_expected(
        "6.2. Consideration and Approval of FY 2024 Budget Adjustment for Streets",
        lookalike,
    ) == {"status": "located", "anchor": 3}

    adjacent_numbered = (
        "1. Consideration and Approval of Parks Plan\n2. Consideration and Approval of Roads Plan\n"
    )
    assert locate_expected("Consideration and Approval of Transit Plan", adjacent_numbered) == {
        "status": "ambiguous",
        "candidates": [1, 2],
    }


# --- the locator and window rescue (review/62 §14.29) -------------------------------------------


def _anchor(title: str, agenda: str):
    found = pct.locate_expected(title, agenda)
    return found.get("anchor") if found["status"] == "located" else found["status"]


def test_locator_reads_hash_dotted_and_letter_labels():
    addison = "Item #R1- Announcements\nItem #R2- Consent Agenda.\n#R10 - \nBudget workshop"
    assert _anchor("Item R1", addison) == 1
    assert _anchor("Item R10", addison) == 3
    assert _anchor("Item S2", "ES1\nClosed session\nS2\nReconvene into regular session") == 3
    work = "B. Briefings\nB.1 Legislative Update\nB.2 Smart Cities Update"
    assert _anchor("Item B.1", work) == 2
    # A letter label is a capital section heading; a lower-case sub-item "e." does not count.
    hlc = "D. OLD BUSINESS\ne. Sign permit\nE. DISCUSSION ON THE COMMISSION REPORT"
    assert _anchor("Item E", hlc) == 3
    # "Items 6-8" still reads as item 6, and "Item IV-A" is not mistaken for section IV.
    assert _anchor("Items 6-8", "5. Minutes\n6. Contract\n7. Lease\n8. Grant") == 2
    assert _anchor("Item IV-A", "IV. NEW BUSINESS\nV. ADJOURN") == "absent"


def test_a_bare_page_number_is_not_an_item_marker():
    agenda = "1. Call to order\n3\n2. Budget hearing\n3. Zoning case"
    assert _anchor("Item 3", agenda) == 4
    # A digit followed by text on the same line still counts, while prose starting with "a "
    # does not count as a lettered item marker.
    assert _anchor("Item 3", "1. Call to order\n3\n3 Zoning case") == 3
    assert _anchor("Item A", "1. Historic review\na ca. 1951 house\nA. New business") == 3


def test_a_descriptive_title_falls_back_to_its_leading_item_number():
    # Dallas (Legistar): the provider title adds the file id the agenda prints on its own line.
    dallas = (
        "27.\nAn ordinance amending Chapter 31, Offenses - Miscellaneous\n23-2577\nOrdinance\n"
        "28.\nAn ordinance amending Chapter 43\n23-2600"
    )
    assert _anchor("27. 23-2577 An ordinance amending Chapter 31, “Offenses”", dallas) == 1


def test_reopen_for_locator_reopens_only_untitled_chapters():
    state = {
        "titles": {
            "a": {"short": "Downtown wayfinding plan"},
            "b": {"short": "Item 65"},
            "c": {"short": "Items 55 - 60 (Part 1 of 2)"},
        },
        "failures": {"b": [], "d": [{"model": "m", "reasons": ["clipped"]}]},
        "provider_fallbacks": ["d"],
        "status": "completed",
    }
    out, reopened = pct.reopen_for_locator(state, ["a", "b", "c", "d"])
    assert reopened == ["b", "c", "d"]
    assert set(out["titles"]) == {"a"} and out["failures"] == {}
    assert out["status"] == "pending" and out["provider_fallbacks"] == []
    assert out["locator_version"] == pct.LOCATOR_VERSION
    # Once current, nothing more is reopened.
    again, none = pct.reopen_for_locator({**out, "titles": {"b": {"short": "Item 65"}}}, ["b"])
    assert none == [] and again["titles"] == {"b": {"short": "Item 65"}}


def test_a_stale_locator_version_sends_the_meeting_back_to_the_lane():
    ep = _episode()
    chapters, ids = _chapter_title_rows(ep)
    ep.provider_chapter_titles = {
        **_chapter_titles_identity(ep, chapters, ids),
        "titles": {cid: {"short": "Real title"} for cid in ids},
        "abstained": [],
        "failures": {},
        "pending": [],
        "provider_fallbacks": [],
        "status": "completed",
    }
    assert episode_needs_chapter_titles(ep)
    ep.provider_chapter_titles["locator_version"] = pct.LOCATOR_VERSION
    assert not episode_needs_chapter_titles(ep)


def test_only_the_single_route_model_names_fallbacks():
    chain = pct.chain_models()
    minimax = "minimaxai/minimax-m3.1-flash"
    assert pct.job_models(minimax) == (minimax, *(m for m in chain if m != minimax))
    assert pct.job_models(chain[0]) == (chain[0],)


def test_the_stage_records_how_many_titles_it_kept(tmp_path, monkeypatch, chain):
    storage = _storage(tmp_path)
    _run(monkeypatch, storage, _many(2), {"model-a": _answers(lambda t: RIGHT[t])})
    rows = [
        json.loads(line)
        for key, _modified in storage.list_objects("llm_packing/")
        for line in _read_text(storage, key, tmp_path).splitlines()
    ]
    valid = [row for row in rows if row.get("kind") == "valid"]
    parts = {part: count for row in valid for part, count in row["parts"].items()}
    assert set(parts) == {"ep-0", "ep-1"} and all(count > 0 for count in parts.values())


def _read_text(storage, key, tmp_path) -> str:
    target = tmp_path / "read.jsonl"
    storage.get_file(key, target)
    return target.read_text(encoding="utf-8")
