import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

import scripts.reconcile_stuck_chapter_agenda as reconcile_module
from citypods.compute.base import JobHandle
from citypods.compute.llm_deferred import write_deferred
from citypods.compute.llm_policy import DeferredLLMRequest, LLMRequestPolicy
from citypods.storage import StorageReadUnavailable
from scripts.reconcile_stuck_chapter_agenda import _apply, _classify_entry, _whole_int
from tests._cas_fake import MemStorage

NOW = datetime(2026, 9, 18, 12, tzinfo=UTC)


def _handle(
    recipe_hash: str,
    *,
    model: str | None,
    ref: str,
    backend: str = "llm-dispatch-v2",
    deferred: bool = False,
    purpose: str = "chapter-agenda",
) -> JobHandle:
    request = None
    if deferred:
        request = DeferredLLMRequest(
            messages=({"role": "user", "content": "test"},),
            policy=LLMRequestPolicy(purpose=purpose),
        )
    return JobHandle(
        task="agenda-item-extract",
        recipe_hash=recipe_hash,
        backend=backend,
        ref=ref,
        model=model,
        deferred_request=request,
    )


def _entry(handle: JobHandle, *, age_hours: float) -> SimpleNamespace:
    created = NOW - timedelta(hours=age_hours)
    return SimpleNamespace(
        decoded=handle,
        data={"created_at": created.isoformat()},
    )


def test_classification_finds_legacy_and_old_handles_but_not_fresh_current_work():
    legacy = _classify_entry(
        _entry(
            _handle(
                "legacy",
                model="mistral/mistral-medium-latest",
                ref="legacy-ref",
            ),
            age_hours=1,
        ),
        now=NOW,
        older_than_hours=24,
    )
    old_current = _classify_entry(
        _entry(
            _handle(
                "old-current",
                model="nvidia/nemotron-3-ultra-550b-a55b:free",
                ref="old-ref",
            ),
            age_hours=25,
        ),
        now=NOW,
        older_than_hours=24,
    )
    fresh = _classify_entry(
        _entry(
            _handle(
                "fresh",
                model="nvidia/nemotron-3-ultra-550b-a55b:free",
                ref="fresh-ref",
            ),
            age_hours=1,
        ),
        now=NOW,
        older_than_hours=24,
    )

    assert legacy["reasons"] == ["legacy-model"]
    assert old_current["reasons"] == ["age"]
    assert fresh is None


def test_apply_cancels_remote_jobs_and_discards_safe_synthetic_handles():
    storage = MemStorage()
    remote = _handle("remote", model="mistral/mistral-medium-latest", ref="remote-ref")
    synthetic = _handle(
        "synthetic",
        model=None,
        ref="deferred:synthetic",
        deferred=True,
    )
    write_deferred(storage, remote.recipe_hash, remote, now=NOW)
    write_deferred(storage, synthetic.recipe_hash, synthetic, now=NOW)
    candidates = [
        _classify_entry(_entry(remote, age_hours=1), now=NOW, older_than_hours=24),
        _classify_entry(_entry(synthetic, age_hours=25), now=NOW, older_than_hours=24),
    ]

    class Backend:
        def cancel_batch(self, refs):
            assert refs == ["remote-ref"]
            return {"cancelled": ["remote-ref"], "in_flight": [], "not_found": []}

    result = _apply(storage, Backend(), candidates)

    assert result["cancelled_count"] == 1
    assert result["discarded_count"] == 2
    assert storage.get_bytes("state/llm_deferred/remote.json") is None
    assert storage.get_bytes("state/llm_deferred/synthetic.json") is None


def test_apply_retains_unsupported_remote_handles_without_deleting_them():
    storage = MemStorage()
    handle = _handle(
        "unsupported",
        model="mistral/mistral-medium-latest",
        ref="legacy-ref",
        backend="litellm",
    )
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidate = _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)

    class Backend:
        def cancel_batch(self, refs):
            assert refs == []
            return {"cancelled": [], "in_flight": [], "not_found": []}

    result = _apply(storage, Backend(), [candidate])

    assert result["discarded_count"] == 0
    assert result["retained_count"] == 1
    assert result["dispositions"] == {"unsupported_remote_retained": 1}
    assert storage.get_bytes("state/llm_deferred/unsupported.json") is not None


def test_apply_retains_a_v2_job_that_is_still_in_flight():
    storage = MemStorage()
    handle = _handle("in-flight", model="mistral/mistral-medium-latest", ref="busy-ref")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidate = _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)

    class Backend:
        def cancel_batch(self, refs):
            return {"cancelled": [], "in_flight": refs, "not_found": []}

    result = _apply(storage, Backend(), [candidate])

    assert result["in_flight_count"] == 1
    assert result["retained_count"] == 1
    assert storage.get_bytes("state/llm_deferred/in-flight.json") is not None


def test_apply_stops_before_the_row_write_budget_and_retains_the_remainder():
    storage = MemStorage()
    handles = [
        _handle(f"remote-{index}", model="mistral/mistral-medium-latest", ref=f"ref-{index}")
        for index in range(3)
    ]
    for handle in handles:
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidates = [
        _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)
        for handle in handles
    ]
    calls = []

    class Backend:
        def cancel_batch(self, refs):
            calls.append(refs)
            return {"cancelled": refs, "in_flight": [], "not_found": []}

    result = _apply(storage, Backend(), candidates, max_row_writes=16)

    assert calls == [["ref-0", "ref-1"]]
    assert result["estimated_row_writes"] == 16
    assert result["write_budget_skipped_count"] == 1
    assert result["dispositions"] == {"superseded": 2, "write_budget_retained": 1}
    assert storage.get_bytes("state/llm_deferred/remote-2.json") is not None


def test_apply_discards_many_candidates_concurrently():
    """Regression for the production timeout: ~4,000 candidates fully sequential took over 1.5
    hours and still didn't finish inside the workflow's 110-minute step timeout. Verifies the
    parallel discard path doesn't lose or double-process anything at a scale well past what a
    single DISCARD_WORKERS batch (16) covers in one round."""
    storage = MemStorage()
    count = 40
    handles = [
        _handle(f"remote-{index}", model="mistral/mistral-medium-latest", ref=f"ref-{index}")
        for index in range(count)
    ]
    for handle in handles:
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidates = [
        _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)
        for handle in handles
    ]

    class Backend:
        def cancel_batch(self, refs):
            return {"cancelled": refs, "in_flight": [], "not_found": []}

    result = _apply(storage, Backend(), candidates)

    assert result["discarded_count"] == count
    assert result["dispositions"] == {"superseded": count}
    assert result["deadline_reached"] is False
    for handle in handles:
        assert storage.get_bytes(f"state/llm_deferred/{handle.recipe_hash}.json") is None


def test_apply_logs_discard_progress_to_stderr(capsys):
    """The timed-out production run's own artifact came back completely empty, with zero output
    anywhere in the workflow log for its entire ~1h39m apply phase -- there was no way to tell
    afterward how much of it actually happened. The discard pass must now be observable while
    it's still running, not just from a final report a killed process might never reach."""
    storage = MemStorage()
    handles = [
        _handle(f"remote-{index}", model="mistral/mistral-medium-latest", ref=f"ref-{index}")
        for index in range(5)
    ]
    for handle in handles:
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidates = [
        _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)
        for handle in handles
    ]

    class Backend:
        def cancel_batch(self, refs):
            return {"cancelled": refs, "in_flight": [], "not_found": []}

    _apply(storage, Backend(), candidates)

    stderr = capsys.readouterr().err
    assert "discarding 5 candidates" in stderr
    assert "discard progress 5/5 (100.0%)" in stderr


def test_apply_stops_early_on_should_stop_and_reports_it(monkeypatch):
    """A stopped run must not silently drop work: candidates not yet discarded when the stop
    fires must still exist in the registry afterward (safe for a later run to pick up), and the
    report must say plainly that it stopped early rather than implying a clean, complete pass."""
    storage = MemStorage()
    count = 10
    handles = [
        _handle(f"remote-{index}", model="mistral/mistral-medium-latest", ref=f"ref-{index}")
        for index in range(count)
    ]
    for handle in handles:
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidates = [
        _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)
        for handle in handles
    ]

    class Backend:
        def cancel_batch(self, refs):
            return {"cancelled": refs, "in_flight": [], "not_found": []}

    # With an in-memory store the single worker could finish all ten discards before the main
    # thread ran its third check, so hold the 4th and later ones until the queue is shut down.
    queue_shut = threading.Event()
    real_discard_deferred = reconcile_module.discard_deferred

    def held_discard_deferred(storage, recipe_hash, *, expected_ref=None):
        if int(recipe_hash.rsplit("-", 1)[-1]) >= 3:
            assert queue_shut.wait(timeout=5), "the executor was never shut down"
        return real_discard_deferred(storage, recipe_hash, expected_ref=expected_ref)

    class ShutdownSignallingExecutor(ThreadPoolExecutor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            super().shutdown(wait=False, cancel_futures=cancel_futures)
            queue_shut.set()
            super().shutdown(wait=wait)

    monkeypatch.setattr(reconcile_module, "discard_deferred", held_discard_deferred)
    monkeypatch.setattr(reconcile_module, "ThreadPoolExecutor", ShutdownSignallingExecutor)

    calls = {"count": 0}

    def should_stop() -> bool:
        calls["count"] += 1
        return calls["count"] >= 3

    # One worker completes in submission order and should_stop() is checked once per completion, so
    # the 3rd discard trips it. The 4th is either already running (held above, then counted once
    # released) or still queued and cancelled; nothing later can run.
    result = _apply(storage, Backend(), candidates, discard_workers=1, should_stop=should_stop)

    assert result["deadline_reached"] is True
    assert result["discarded_count"] in (3, 4)
    assert result["discarded_count"] + result["retained_count"] < count
    remaining = [
        handle
        for handle in handles
        if storage.get_bytes(f"state/llm_deferred/{handle.recipe_hash}.json") is not None
    ]
    assert len(remaining) == count - result["discarded_count"]


def test_apply_incorporates_a_discard_still_in_flight_when_the_stop_fired():
    """Regression for a CodeRabbit review finding on the fix above: a discard already running
    (not merely queued) when should_stop() fires must still have its real, already-executed
    mutation counted in the report -- executor.shutdown must wait for it and its outcome must be
    folded into discarded_count/dispositions, not silently dropped just because the main loop
    broke before observing its completion. Uses a controllable block/release instead of relying
    on natural thread-scheduling timing, so this is deterministic rather than a timing race."""
    storage = MemStorage()
    handles = [
        _handle(f"remote-{index}", model="mistral/mistral-medium-latest", ref=f"ref-{index}")
        for index in range(3)
    ]
    for handle in handles:
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    candidates = [
        _classify_entry(_entry(handle, age_hours=25), now=NOW, older_than_hours=24)
        for handle in handles
    ]

    class Backend:
        def cancel_batch(self, refs):
            return {"cancelled": refs, "in_flight": [], "not_found": []}

    # 3 workers for 3 candidates means every discard_deferred call starts immediately, so
    # "remote-2" is guaranteed to already be running (blocked here) by the time should_stop() is
    # first checked -- exactly the "in flight, not yet consumed" scenario being regression-tested.
    held_released = threading.Event()
    real_discard_deferred = reconcile_module.discard_deferred

    def blocking_discard_deferred(storage, recipe_hash, *, expected_ref=None):
        if recipe_hash == "remote-2":
            assert held_released.wait(timeout=5), "test did not release the held discard in time"
        return real_discard_deferred(storage, recipe_hash, expected_ref=expected_ref)

    def should_stop() -> bool:
        # Let the deliberately-held discard proceed once the run has decided to stop, mirroring
        # a real deadline: in-flight work is allowed to finish, only new admission stops.
        held_released.set()
        return True

    reconcile_module.discard_deferred = blocking_discard_deferred
    try:
        result = _apply(storage, Backend(), candidates, discard_workers=3, should_stop=should_stop)
    finally:
        reconcile_module.discard_deferred = real_discard_deferred

    assert result["deadline_reached"] is True
    assert result["discarded_count"] == 3
    for handle in handles:
        assert storage.get_bytes(f"state/llm_deferred/{handle.recipe_hash}.json") is None


def test_apply_retains_an_unavailable_record_and_continues():
    class _UnavailableStorage(MemStorage):
        unavailable_key = None

        def get_file(self, key, local_path):
            if key == self.unavailable_key:
                raise StorageReadUnavailable(key, TimeoutError("connection reset"))
            return super().get_file(key, local_path)

    storage = _UnavailableStorage()
    unavailable = _handle(
        "unavailable",
        model=None,
        ref="deferred:unavailable",
        deferred=True,
    )
    good = _handle(
        "good-after-unavailable",
        model=None,
        ref="deferred:good-after-unavailable",
        deferred=True,
    )
    write_deferred(storage, unavailable.recipe_hash, unavailable, now=NOW)
    write_deferred(storage, good.recipe_hash, good, now=NOW)
    storage.unavailable_key = "state/llm_deferred/unavailable.json"
    candidates = [
        _classify_entry(_entry(unavailable, age_hours=25), now=NOW, older_than_hours=24),
        _classify_entry(_entry(good, age_hours=25), now=NOW, older_than_hours=24),
    ]

    class Backend:
        def cancel_batch(self, refs):
            assert refs == []
            return {"cancelled": [], "in_flight": [], "not_found": []}

    result = _apply(storage, Backend(), candidates)

    assert result["discarded_count"] == 1
    assert result["retained_count"] == 1
    assert result["dispositions"] == {
        "record_unavailable_retained": 1,
        "superseded": 1,
    }
    assert len(result["errors"]) == 1
    assert "unavailable" in result["errors"][0]
    assert storage.get_bytes("state/llm_deferred/unavailable.json") is not None
    assert storage.get_bytes("state/llm_deferred/good-after-unavailable.json") is None


def test_whole_int_accepts_github_actions_decimal_formatted_number_inputs():
    """A GitHub Actions `workflow_dispatch` input declared `type: number` renders as a decimal-
    formatted string (e.g. "25000.0") even for a plain integer value or default -- confirmed live
    when --max-row-writes used bare `type=int`: `int("25000.0")` raised ValueError and argparse
    failed the whole workflow before it classified a single record."""
    assert _whole_int("25000") == 25000
    assert _whole_int("25000.0") == 25000
    assert _whole_int("0.0") == 0


def test_whole_int_rejects_a_genuine_fraction():
    import argparse

    with pytest.raises(argparse.ArgumentTypeError):
        _whole_int("25000.5")


def test_main_parses_decimal_formatted_number_inputs_end_to_end(monkeypatch):
    """Integration-level guard: exercises the actual argparse wiring in main(), not just
    _whole_int in isolation, so a future change to how --max-row-writes is declared can't
    silently reintroduce the same failure."""
    import scripts.reconcile_stuck_chapter_agenda as reconcile_module

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(reconcile_module, "run", fake_run)

    exit_code = reconcile_module.main(
        [
            "--dry-run",
            "--older-than-hours",
            "0.0",
            "--max-row-writes",
            "25000.0",
        ]
    )

    assert exit_code == 0
    assert captured["older_than_hours"] == 0.0
    assert captured["max_row_writes"] == 25000
    assert isinstance(captured["max_row_writes"], int)


def test_run_rejects_a_non_positive_run_time_budget():
    import pytest

    from scripts.reconcile_stuck_chapter_agenda import run

    with pytest.raises(ValueError, match="--run-time-budget-minutes"):
        run(
            apply=False,
            site_config_path="unused",
            output_dir="unused",
            older_than_hours=24,
            run_time_budget_minutes=0,
        )


def test_main_wires_the_run_time_budget_through_to_run(monkeypatch):
    import scripts.reconcile_stuck_chapter_agenda as reconcile_module

    captured = {}

    def fake_run(**kwargs):
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(reconcile_module, "run", fake_run)

    exit_code = reconcile_module.main(
        ["--dry-run", "--older-than-hours", "24", "--run-time-budget-minutes", "45.0"]
    )

    assert exit_code == 0
    assert captured["run_time_budget_minutes"] == 45.0
    # main() must install signal handlers and hand run() a real _StopState, not None, so a
    # SIGTERM from the workflow's own timeout can still reach an in-progress apply/discard pass.
    assert isinstance(captured["stop_state"], reconcile_module._StopState)


def test_main_defaults_the_run_time_budget_comfortably_under_the_workflow_step_timeout(
    monkeypatch,
):
    """The workflow wraps this script's own step in a 110-minute timeout; the internal default
    must leave real margin for the final report print/artifact upload, not race it."""
    import scripts.reconcile_stuck_chapter_agenda as reconcile_module

    captured = {}
    monkeypatch.setattr(reconcile_module, "run", lambda **kwargs: captured.update(kwargs) or 0)

    reconcile_module.main(["--dry-run", "--older-than-hours", "24"])

    assert 0 < captured["run_time_budget_minutes"] < 110


def _tag_handle(recipe_hash: str, *, model: str | None = "google/gemma-4-31b-it") -> JobHandle:
    return JobHandle(
        task="tag",
        recipe_hash=recipe_hash,
        backend="llm-dispatch-v2",
        ref=f"job-{recipe_hash}",
        model=model,
    )


PRELABEL_RECIPE = "0123456789abcdef-fedcba9876543210"


def test_chapter_agenda_lane_ignores_prelabeler_handles():
    assert (
        _classify_entry(
            _entry(_tag_handle(PRELABEL_RECIPE), age_hours=30), now=NOW, older_than_hours=24
        )
        is None
    )


def _judge_handle(recipe_hash: str, *, model: str, ref: str = "ref", age_hours: float = 1):
    """An r6-judge handle: a task/purpose the chapter-agenda lane does not recognize."""
    return _entry(
        JobHandle(
            task="moment-judge",
            recipe_hash=recipe_hash,
            backend="llm-dispatch-v2",
            ref=ref,
            model=model,
        ),
        age_hours=age_hours,
    )


def test_any_lane_flags_a_retired_model_regardless_of_task_purpose_or_age():
    current_models = frozenset({"qwen/qwen3.8-27b", "gemini/gemini-3.6-flash"})

    retired = _classify_entry(
        _judge_handle("retired", model="meta-llama/llama-4-maverick", age_hours=1),
        now=NOW,
        older_than_hours=24,
        lane="any",
        current_models=current_models,
    )
    assert retired is not None
    assert retired["reasons"] == ["legacy-model"]
    assert retired["remote_v2"]


def test_any_lane_ignores_a_live_model_even_when_old():
    current_models = frozenset({"qwen/qwen3.8-27b", "gemini/gemini-3.6-flash"})

    # This is exactly the shape #1864 fixed: a live model's backlog waiting on capacity, not a
    # dead job. The 'any' lane must never flag it on age alone (see module docstring).
    live_but_old = _classify_entry(
        _judge_handle("live", model="gemini/gemini-3.6-flash", age_hours=1000),
        now=NOW,
        older_than_hours=24,
        lane="any",
        current_models=current_models,
    )
    assert live_but_old is None


def test_any_lane_flags_a_model_whose_only_configured_routes_are_paused():
    live = frozenset({"qwen/qwen3.8-27b"})
    configured = frozenset({"qwen/qwen3.8-27b", "typesafe/jev-1.13"})

    paused = _classify_entry(
        _judge_handle("paused", model="typesafe/jev-1.13", age_hours=1),
        now=NOW,
        older_than_hours=24,
        lane="any",
        current_models=live,
        configured_models=configured,
    )
    assert paused is not None
    assert paused["reasons"] == ["paused-model"]
    assert paused["remote_v2"]


def test_any_lane_without_the_configured_set_still_reports_a_paused_model_as_legacy():
    # Callers that pass only the live set cannot distinguish "absent" from "configured but
    # paused"; both stay on the original legacy-model reason.
    classified = _classify_entry(
        _judge_handle("paused", model="typesafe/jev-1.13", age_hours=1),
        now=NOW,
        older_than_hours=24,
        lane="any",
        current_models=frozenset({"qwen/qwen3.8-27b"}),
    )
    assert classified is not None
    assert classified["reasons"] == ["legacy-model"]


def test_catalog_route_health_separates_configured_models_from_live_ones(tmp_path):
    catalog = tmp_path / "dispatch_limits.json"
    catalog.write_text(
        json.dumps(
            {
                "model_routes_map": {
                    "live/model": ["live_route", "paused_route"],
                    "paused/model": ["paused_route", "also_paused"],
                    "unlisted/model": ["not_in_routes_by_id"],
                },
                "routes_by_id": {
                    "live_route": {"rpd": 12},
                    "paused_route": {"rpd": 0},
                    "also_paused": {"rpd": 0},
                },
            }
        )
    )
    configured, live = reconcile_module._catalog_route_health(catalog)
    assert configured == frozenset({"live/model", "paused/model", "unlisted/model"})
    # One live route is enough; a route id absent from routes_by_id is not a zero.
    assert live == frozenset({"live/model", "unlisted/model"})
    assert reconcile_module.current_catalog_models(catalog) == live


def test_summary_groups_candidates_by_lane_and_model():
    summary = reconcile_module._summary(
        [
            {
                "purpose": "remedy:p3",
                "model": "typesafe/jev-1.13",
                "reasons": ["paused-model"],
                "remote_v2": True,
            },
            {
                "purpose": "remedy:p3",
                "model": "typesafe/jev-1.13",
                "reasons": ["paused-model"],
                "remote_v2": True,
            },
            {
                "purpose": "judge:anchor",
                "model": None,
                "reasons": ["legacy-model"],
                "remote_v2": False,
            },
        ]
    )
    assert summary["by_lane_model"] == {
        "judge:anchor": {"<unresolved>": 1},
        "remedy:p3": {"typesafe/jev-1.13": 2},
    }


def test_any_lane_resolves_aliases_on_both_sides():
    from citypods.compute.llm_policy import MODEL_ALIASES, canonical_model

    aliased = next(iter(MODEL_ALIASES))
    current_models = frozenset({canonical_model(aliased)})

    assert (
        _classify_entry(
            _judge_handle("aliased", model=aliased, age_hours=1),
            now=NOW,
            older_than_hours=24,
            lane="any",
            current_models=current_models,
        )
        is None
    )


def test_any_lane_requires_the_current_model_set():
    with pytest.raises(ValueError, match="current catalog"):
        _classify_entry(
            _judge_handle("no-set", model="meta-llama/llama-4-maverick"),
            now=NOW,
            older_than_hours=24,
            lane="any",
        )


def test_current_catalog_models_reads_the_compiled_catalog_and_canonicalizes(tmp_path):
    from citypods.compute.llm_policy import MODEL_ALIASES, canonical_model

    aliased = next(iter(MODEL_ALIASES))
    catalog = tmp_path / "dispatch_limits.json"
    catalog.write_text(
        json.dumps({"model_routes_map": {aliased: ["r1"], "already/canonical": ["r2"]}})
    )
    models = reconcile_module.current_catalog_models(catalog)
    assert models == frozenset({canonical_model(aliased), "already/canonical"})


def test_lane_model_counts_cover_every_decodable_handle():
    entries = [
        _entry(
            _handle("a", model="typesafe/jev-1.13", ref="job-a", deferred=True),
            age_hours=1,
        ),
        _entry(
            _handle(
                "b",
                model="meta-llama/llama-4-maverick",
                ref="job-b",
                deferred=True,
                purpose="r6-judge",
            ),
            age_hours=1,
        ),
        # A handle with no deferred request has no lane and is counted as unresolved.
        _entry(_handle("c", model=None, ref="job-c"), age_hours=1),
        # Undecodable snapshots are ignored rather than counted as unresolved.
        _entry(None, age_hours=1),
    ]
    assert reconcile_module._lane_model_counts(entries) == {
        "<unresolved>": {"<unresolved>": 1},
        "chapter-agenda": {"typesafe/jev-1.13": 1},
        "r6-judge": {"meta-llama/llama-4-maverick": 1},
    }


def test_registry_decoded_separates_handles_from_other_records():
    entries = [
        _entry(_handle("a", model="qwen/qwen3.8-27b", ref="job-a"), age_hours=1),
        _entry(None, age_hours=1),
        _entry(None, age_hours=1),
    ]
    assert reconcile_module._registry_decoded(entries) == {"handles": 1, "skipped": 2}


def test_lane_choices_include_any():
    assert reconcile_module.LANE_CHOICES == (*reconcile_module.LANES, "any")


@pytest.mark.parametrize("age", [-1.0, float("nan"), float("inf"), -float("inf")])
def test_run_rejects_invalid_minimum_age(age):
    with pytest.raises(ValueError, match="--older-than-hours"):
        reconcile_module.run(
            apply=False, site_config_path="unused", output_dir="unused", older_than_hours=age
        )


def test_main_zero_age_reaches_real_classification(monkeypatch, capsys):
    storage = MemStorage()
    handle = _handle("fresh", model=next(iter(reconcile_module.CURRENT_MODELS)), ref="fresh-job")
    monkeypatch.setattr(reconcile_module, "load_site_config", lambda path: {})
    monkeypatch.setattr(reconcile_module, "make_storage", lambda *a: storage)
    monkeypatch.setattr(
        reconcile_module,
        "load_deferred_snapshot",
        lambda *a, **k: SimpleNamespace(
            entries=[_entry(handle, age_hours=1)],
            listed_count=1,
            omitted_count=0,
            unavailable_reads=[],
            deadline_reached=False,
        ),
    )

    assert reconcile_module.main(["--dry-run", "--older-than-hours", "0.0"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["older_than_hours"] == 0.0
    assert report["candidates"][0]["reasons"] == ["age"]
    assert storage.get_bytes("state/llm_deferred/fresh.json") is None
