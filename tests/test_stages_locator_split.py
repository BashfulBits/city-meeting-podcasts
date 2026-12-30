"""Stage wiring for the locator split (GH#2651): enqueue parts, default off."""

from __future__ import annotations

import json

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
        monkeypatch.delenv(LOCATOR_SPLIT_ENV, raising=False)
    else:
        monkeypatch.setenv(LOCATOR_SPLIT_ENV, "0")
    storage = LocalStorage(root=tmp_path / "s", url_prefix="https://cdn")
    ep = _make_episode("ep-split")
    _put_storage_bytes(storage, ep.transcript_key, _long_vtt())
    ctx = _ctx(storage)
    if max_dispatches is not None:
        ctx.chapter_locator_max_dispatches = max_dispatches
    return storage, ep, ctx


def _handle(i):
    return JobHandle(task="agenda-chapter-locate", ref=f"r{i}", recipe_hash=f"h{i}", backend="fake")


def test_disabled_still_holds_over_cap(tmp_path, monkeypatch):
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


def test_unplannable_packet_stays_held(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch, cap=20)
    backend = FakeBackend(_handle(0))
    ctx.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    assert stats.defer_reasons == {"locator-over-input-cap": 1}
    assert backend.enqueue_calls == [] and not stats.errors


def _complete_all_parts(storage, ep, ctx, *, answers=None):
    """Run once to learn the plan, then store a completed result for every part."""
    from citypods.compute.llm_deferred import look_up_deferred, write_deferred

    backend = FakeBackend()
    backend.enqueue_batch = lambda jobs, _b=backend: (
        _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
    )
    ctx.chapter_llm_backend = backend
    ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    recipes = ep.generated_agenda_candidates["locator_split"]["part_recipes"]
    for i, recipe in enumerate(recipes):
        content = (answers or {}).get(i, '{"anchors": []}')
        write_deferred(
            storage,
            recipe,
            JobResult(task="agenda-chapter-locate", recipe_hash=recipe, output=content, model="m"),
        )
    ctx2 = _ctx(storage)
    cache_backend = FakeBackend()
    cache_backend.enqueue_batch = lambda jobs: [
        look_up_deferred(storage, j.recipe_hash) for j in jobs
    ]
    ctx2.chapter_llm_backend = cache_backend
    return recipes, ctx2, cache_backend


def _part_counts(storage, tmp_path):
    import json

    counts = {}
    for key, _modified in storage.list_objects("llm_packing/"):
        storage.get_file(key, tmp_path / "rows.jsonl")
        for line in (tmp_path / "rows.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row.get("kind") == "valid":
                counts[row["recipe_hash"]] = sum(row["parts"].values())
    return counts


def _anchor_json(item, unit_id):
    import json

    return json.dumps(
        {
            "anchors": [
                {
                    "agenda_item_index": item,
                    "unit_id": unit_id,
                    "transition_quote": "quote text",
                    "confidence": 0.8,
                    "rationale": "r",
                }
            ]
        }
    )


def _verified_map(recipes, start_index, *, excluded_model="m"):
    from citypods.chapter_artifacts import recipe_hash

    return {
        str(i): recipe_hash(
            task="agenda-chapter-locate-empty-verify",
            base_recipe=recipes[i],
            excluded_model=excluded_model,
        )
        for i in range(start_index, len(recipes))
    }


def test_completed_parts_merge_and_finalize_through_the_normal_path(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    # item 0 anchors in part 1 (u00003); the accepted agenda has one accepted item (index 0)
    recipes, ctx2, backend = _complete_all_parts(
        storage, ep, ctx, answers={0: _anchor_json(0, "u00003")}
    )
    ep.generated_agenda_candidates["locator_split_verified_empty"] = _verified_map(recipes, 1)
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx2)
    assert not stats.errors, stats.errors
    raw = ep.generated_agenda_candidates
    assert raw["locator_status"] == "completed"
    assert raw["locator_routing_version"] == "size-split-v1"
    assert raw["locator_split"]["part_recipes"] == recipes
    assert [c["start"] for c in ep.generated_chapters] == [60.0]
    assert stats.ran == 1
    assert ctx2.chapter_locator_dispatches_count == 0  # nothing was sent to a provider
    counts = _part_counts(storage, tmp_path)
    assert [counts[recipe] for recipe in recipes] == [1] + [0] * (len(recipes) - 1)


def test_invalid_part_is_discarded_once_then_blocks(tmp_path, monkeypatch):
    from citypods.compute.llm_deferred import look_up_deferred

    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    # part 1 returns a unit that is not in its window
    recipes, ctx2, backend = _complete_all_parts(
        storage, ep, ctx, answers={0: _anchor_json(0, "u00199")}
    )
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx2)
    assert stats.errors and "invalid split parts [0]" in stats.errors[0]
    assert look_up_deferred(storage, recipes[0]) is None  # discarded so it is re-sent
    assert look_up_deferred(storage, recipes[1]) is not None  # siblings untouched
    assert ep.generated_agenda_candidates["locator_split_retries"] == 1
    assert _part_counts(storage, tmp_path)[recipes[0]] == 0
    assert ep.generated_agenda_candidates.get("locator_status") != "completed"


def test_merged_result_storage_failure_is_an_episode_error_not_a_crash(tmp_path, monkeypatch):
    import citypods.chapter_locator_split_stage as split_stage

    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    recipes, ctx2, backend = _complete_all_parts(
        storage, ep, ctx, answers={0: _anchor_json(0, "u00003")}
    )
    ep.generated_agenda_candidates["locator_split_verified_empty"] = _verified_map(recipes, 1)

    def boom(*args, **kwargs):
        raise OSError("upload failed")

    monkeypatch.setattr(split_stage, "merged_result_job", boom)
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx2)
    assert any("recording merged result" in e for e in stats.errors)
    assert ep.generated_agenda_candidates.get("locator_status") != "completed"


def test_provider_chapter_exclusion_cancels_queued_split_parts(tmp_path, monkeypatch):
    from citypods.compute.llm_deferred import write_deferred
    from citypods.stages import _cancel_chapter_fallbacks

    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    for i in range(2):
        write_deferred(
            storage,
            f"part{i}",
            JobHandle(
                task="agenda-chapter-locate", ref=f"ref{i}", recipe_hash=f"part{i}", backend="fake"
            ),
        )

    class Canceller:
        def __init__(self):
            self.refs = None

        def cancel_batch(self, refs):
            self.refs = list(refs)
            return {"cancelled": list(refs)}

    canceller = Canceller()
    ctx.chapter_llm_backend = canceller

    class Stats:
        errors: list = []

    _cancel_chapter_fallbacks(
        ctx, Stats(), [{"locator_split": {"part_recipes": ["part0", "part1"]}}]
    )
    assert canceller.refs == ["ref0", "ref1"]
    from citypods.compute.llm_deferred import look_up_deferred

    assert look_up_deferred(storage, "part0") is None


def test_a_packet_the_worker_failed_as_too_large_is_replanned_as_parts(tmp_path, monkeypatch):
    # Under every catalog cap, but no remaining route would take it (a larger one was retired).
    storage, ep, ctx = _setup(tmp_path, monkeypatch, cap=100_000)
    original: list[str] = []

    def only_the_whole_packet(_storage, recipe):
        original.extend([] if original else [recipe])
        return recipe == original[0]

    monkeypatch.setattr(
        "citypods.compute.llm_deferred.structurally_unadmissible", only_the_whole_packet
    )
    backend = FakeBackend(outcomes=[_handle(i) for i in range(64)])
    backend.enqueue_batch = lambda jobs, _b=backend: (
        _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
    )
    ctx.chapter_llm_backend = backend
    ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    assert len(backend.submitted_jobs) >= 2
    assert ep.generated_agenda_candidates["locator_split"]["parts"] == len(backend.submitted_jobs)


def test_a_refused_split_part_is_cut_smaller_instead_of_rebuilt(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    refused: set[str] = set()
    monkeypatch.setattr(
        "citypods.compute.llm_deferred.structurally_unadmissible",
        lambda _storage, recipe: recipe in refused,
    )

    def run():
        backend = FakeBackend(outcomes=[_handle(i) for i in range(64)])
        backend.enqueue_batch = lambda jobs, _b=backend: (
            _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
        )
        ctx.chapter_llm_backend = backend
        ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
        return [job.recipe_hash for job in backend.submitted_jobs]

    first = run()
    refused.add(first[0])
    second = run()
    assert len(second) > len(first) and not refused & set(second)


def test_a_held_over_cap_packet_is_recorded_for_a_warning_issue(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch, enabled=False)
    path = tmp_path / "oversize.jsonl"
    monkeypatch.setenv("CITYPODS_OVERSIZE_REPORT", str(path))
    ctx.chapter_llm_backend = FakeBackend(_handle(0))
    ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    [event] = [json.loads(line) for line in path.read_text().splitlines()]
    assert event["lane"] == "chapter-locator" and event["uid"]
    assert event["input_tokens"] > event["limit"]


def test_a_plan_whose_every_cut_is_refused_sends_nothing(tmp_path, monkeypatch):
    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "citypods.compute.llm_deferred.structurally_unadmissible", lambda _storage, _recipe: True
    )
    backend = FakeBackend(outcomes=[_handle(i) for i in range(64)])
    backend.enqueue_batch = lambda jobs, _b=backend: _b.submitted_jobs.extend(jobs) or []
    ctx.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    assert backend.submitted_jobs == []
    assert stats.defer_reasons == {"locator-over-input-cap": 1}


def test_worker_part_tier_shrinks_parts_to_counted_token_limit(tmp_path, monkeypatch):
    from citypods.compute import token_count

    storage, ep, ctx = _setup(tmp_path, monkeypatch, cap=5000)
    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    # 1 char = 1 token (4x denser than chars/4), so raw budget fits 5000 while real count is ~4x.
    monkeypatch.setattr(token_count, "_load", lambda _spec: len)

    from types import SimpleNamespace

    backend = FakeBackend(outcomes=[_handle(i) for i in range(64)])
    backend.config = SimpleNamespace(dispatch_v2_url="https://worker.test")
    backend.dispatch_v2_pack_ceiling = lambda model, purpose, **_kwargs: {
        "counted_admission": True,
        "routes": [
            {
                "route_id": "minimax-r",
                "model": "minimaxai/minimax-m3.1-flash",
                "token_limit": 12000,
                "input_estimate_limit": 5000,
                "daily_requests": 100,
            }
        ],
    }
    backend.enqueue_batch = lambda jobs, _b=backend: (
        _b.submitted_jobs.extend(jobs) or [_handle(i) for i, _ in enumerate(jobs)]
    )
    ctx.chapter_llm_backend = backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx)
    assert not stats.errors
    assert len(backend.submitted_jobs) >= 2
    from citypods.chapter_locator import LOCATOR_CONTRACT
    from citypods.compute.llm import contract_payload

    contract = contract_payload(LOCATOR_CONTRACT)
    for job in backend.submitted_jobs:
        counted = token_count.count_input_tokens(
            "minimaxai/minimax-m3.1-flash", job.inputs["messages"], contract
        )
        assert counted is not None and counted <= 12000


def test_plan_split_does_not_skip_usable_budget_below_overhead_floor(tmp_path, monkeypatch):
    from citypods.chapter_artifacts import AgendaCandidate, AgendaCandidatesArtifact
    from citypods.chapter_locator import LOCATOR_CONTRACT, build_locator_units
    from citypods.chapter_locator_split_stage import plan_split
    from citypods.compute import token_count
    from citypods.compute.llm import contract_payload
    from citypods.compute.packet_sizing import SizeTier

    _shrink_bands(monkeypatch, v4_max=10, cap=50_000)
    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    # 1 char = 1 token (4x denser than chars/4), so initial unsplit/split parts exceed limit,
    # and budget * limit / worst * 0.98 would undershoot overhead + PART_PROMPT_RESERVE_TOKENS.
    monkeypatch.setattr(token_count, "_load", lambda _spec: len)

    units, _ = build_locator_units(words_data=None, vtt_data=_long_vtt(200))
    agenda = AgendaCandidatesArtifact(
        recipe="r",
        episode_uid="ep-floor",
        source_hash="sh",
        model="m",
        prompt_version="1",
        items=[
            AgendaCandidate(
                index=i,
                kind="item",
                title=f"Item {i}: " + "agenda detail " * 8,
                evidence_text="ev " * 8,
                line_start=i + 1,
                line_end=i + 2,
                locator_cues=["cue"],
                display_ref=str(i),
                status="accepted",
            )
            for i in range(6)
        ],
    )
    tier = SizeTier(limit=15_000, daily_requests=100, model="minimaxai/minimax-m3.1-flash")
    plan = plan_split(
        episode_uid="ep-floor",
        agenda=agenda,
        transcript_hash="th",
        units=units,
        input_tokens=60_000,
        max_part_tokens=5_000,
        part_token_tier=tier,
    )
    contract = contract_payload(LOCATOR_CONTRACT)
    assert len(plan.jobs) >= 2
    for job in plan.jobs:
        counted = token_count.count_input_tokens(
            "minimaxai/minimax-m3.1-flash", job.inputs["messages"], contract
        )
        assert counted is not None and counted <= 15_000


def test_empty_split_part_retries_on_alternate_model_and_adopts_anchors(tmp_path, monkeypatch):
    from citypods.chapter_locator import MINIMAX_LOCATOR_MODEL, NEMOTRON_LOCATOR_MODEL
    from citypods.compute.base import JobResult
    from citypods.compute.llm_deferred import look_up_deferred, write_deferred

    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    # All parts initially return empty ({}).
    recipes, ctx2, _ = _complete_all_parts(storage, ep, ctx, answers={})
    # Mark part 1 as produced by MiniMax and parts 0, 2..N as already verified empty.
    write_deferred(
        storage,
        recipes[1],
        JobResult(
            task="agenda-chapter-locate",
            recipe_hash=recipes[1],
            output='{"anchors": []}',
            model=MINIMAX_LOCATOR_MODEL,
        ),
    )
    verified = _verified_map(recipes, 0)
    del verified["1"]
    ep.generated_agenda_candidates["locator_split_verified_empty"] = verified
    submitted = []
    verify_backend = FakeBackend()
    verify_backend.enqueue_batch = lambda jobs: [
        look_up_deferred(storage, j.recipe_hash)
        or (
            submitted.append(j)
            or JobResult(
                task="agenda-chapter-locate",
                recipe_hash=j.recipe_hash,
                output={"choices": [{"message": {"content": _anchor_json(0, "u00025")}}]},
                model=NEMOTRON_LOCATOR_MODEL,
            )
        )
        for j in jobs
    ]
    ctx2.chapter_llm_backend = verify_backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx2)
    assert not stats.errors, stats.errors
    assert len(submitted) == 1
    assert submitted[0].inputs["llm_policy"].allowed_models == (
        NEMOTRON_LOCATOR_MODEL,
        "deepseek/deepseek-v4-flash",
        "moonshotai/kimi-k3.1-pro",
        "reflection/beam-contributor",
    )
    assert MINIMAX_LOCATOR_MODEL not in submitted[0].inputs["llm_policy"].allowed_models
    assert ep.generated_agenda_candidates["locator_status"] == "completed"
    assert [c["agenda_item_index"] for c in ep.generated_chapters] == [0]


def test_empty_split_part_verified_empty_twice_accepts_and_completes(tmp_path, monkeypatch):
    from citypods.chapter_locator import MINIMAX_LOCATOR_MODEL, NEMOTRON_LOCATOR_MODEL
    from citypods.compute.base import JobResult
    from citypods.compute.llm_deferred import look_up_deferred, write_deferred

    storage, ep, ctx = _setup(tmp_path, monkeypatch)
    recipes, ctx2, _ = _complete_all_parts(storage, ep, ctx, answers={0: _anchor_json(0, "u00003")})
    write_deferred(
        storage,
        recipes[1],
        JobResult(
            task="agenda-chapter-locate",
            recipe_hash=recipes[1],
            output='{"anchors": []}',
            model=MINIMAX_LOCATOR_MODEL,
        ),
    )
    ep.generated_agenda_candidates["locator_split_verified_empty"] = _verified_map(recipes, 2)
    submitted = []
    verify_backend = FakeBackend()
    verify_backend.enqueue_batch = lambda jobs: [
        look_up_deferred(storage, j.recipe_hash)
        or (
            submitted.append(j)
            or JobResult(
                task="agenda-chapter-locate",
                recipe_hash=j.recipe_hash,
                output={"choices": [{"message": {"content": '{"anchors": []}'}}]},
                model=NEMOTRON_LOCATOR_MODEL,
            )
        )
        for j in jobs
    ]
    ctx2.chapter_llm_backend = verify_backend
    stats = ChapterBoundaryLocatorStage().process(None, _make_city(), [ep], ctx2)
    assert not stats.errors, stats.errors
    assert len(submitted) == 1
    assert "1" in ep.generated_agenda_candidates["locator_split_verified_empty"]
    assert ep.generated_agenda_candidates["locator_status"] == "completed"
    assert [c["start"] for c in ep.generated_chapters] == [60.0]
