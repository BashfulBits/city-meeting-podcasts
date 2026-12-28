from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm import (
    LLMDispatchRejectedError,
    LLMDispatchTerminalError,
    LLMStructuredOutputError,
    LLMUpstreamPassthroughError,
)
from citypods.compute.llm_deferred import DeferredSnapshot, DeferredSnapshotEntry
from citypods.compute.llm_policy import DeferredLLMRequest, LLMRequestPolicy
from citypods.storage import StorageReadUnavailable
from scripts import llm_deferred_sweep


def _handle(recipe_hash: str) -> JobHandle:
    return JobHandle(
        task="tag", recipe_hash=recipe_hash, backend="litellm", ref="deferred:" + recipe_hash
    )


def _snapshot(handles):
    return DeferredSnapshot(
        [
            DeferredSnapshotEntry(
                key=f"state/llm_deferred/{handle.recipe_hash}.json",
                last_modified=None,
                data={"status": "pending", "created_at": "2026-01-01T00:00:00+00:00"},
                decoded=handle,
            )
            for handle in handles
        ]
    )


def test_sweep_registers_known_contracts_before_reconciling():
    """The sweep runs as its own process, separate from whatever Stage originally submitted a
    pending "tag" job -- citypods.compute.structured's registry is a plain in-memory dict, so
    response_model("topic-tags") only resolves if something in *this* process registered it.
    Without _register_known_contracts(), every pending "tag" record would fail to reconcile
    forever (caught per-record, logged, never actually completed) until its 38-day TTL expired."""
    from citypods.compute.structured import response_model

    llm_deferred_sweep._register_known_contracts()

    assert response_model("topic-tags") is not None
    assert response_model("moment-extraction") is not None
    assert response_model("unexpected-body-remedy") is not None
    # 2026-12-02: chapter-title jobs carry this contract name; unregistered here, the sweep can
    # never validate one in its own process.
    assert response_model("chapter-title-window") is not None


def test_sweep_reports_zero_when_storage_is_unavailable(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: None)

    assert llm_deferred_sweep.main([]) == 0
    assert "nothing to do" in capsys.readouterr().err


def test_sweep_reconciles_pending_records_and_prunes(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)

    handles = [_handle("recipe-1"), _handle("recipe-2"), _handle("recipe-3")]
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot(handles),
    )
    prune_kwargs = {}

    def _capturing_prune(_storage, _snapshot, **kw):
        prune_kwargs.update(kw)
        return 2

    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        _capturing_prune,
    )

    results = {
        "recipe-1": JobResult(task="tag", recipe_hash="recipe-1", output={}, model="m"),
        "recipe-2": None,  # still pending
    }

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, handle):
            if handle.recipe_hash == "recipe-3":
                raise RuntimeError("boom")
            return results[handle.recipe_hash]

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    out = capsys.readouterr()
    assert "3 pending seen" in out.out
    assert "1 completed" in out.out
    assert "1 still pending observations" in out.out
    assert "1 failed" in out.out
    assert "2 pruned" in out.out
    assert '"event": "llm_deferred_snapshot_load_started"' in out.out
    assert '"snapshot": {"deadline_reached": false' in out.out
    assert "recipe-3" in out.err
    # Pruning is storage-only now that there are no v1 Worker records to purge alongside it.
    assert "backend" not in prune_kwargs


def test_sweep_requests_detailed_v2_scheduler_diagnostics(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot([]),
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda *_args, **_kwargs: 0,
    )
    detail_requests = []

    class FakeBackend:
        name = "litellm"
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def dispatch_v2_stats(self, *, detail=False):
            detail_requests.append(detail)
            return {"diagnostics": detail}

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: FakeBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert detail_requests == [True]
    assert '"v2_scheduler": {"diagnostics": true}' in capsys.readouterr().out


def test_full_prune_mode_lists_canonical_registry_without_reconciling(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)

    snapshot_kwargs = {}
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **kwargs: snapshot_kwargs.update(kwargs) or _snapshot([]),
    )
    prune_kwargs = {}
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **kwargs: prune_kwargs.update(kwargs) or 3,
    )

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main(["--full-prune-only"]) == 0
    assert snapshot_kwargs["include_ineligible"] is True
    assert "should_stop" in snapshot_kwargs
    assert "backend" not in prune_kwargs
    out = capsys.readouterr().out
    assert '"event": "llm_deferred_full_prune_started"' in out
    assert '"event": "llm_deferred_full_prune_end"' in out
    assert '"pruned": 3' in out


def test_sweep_reports_unavailable_snapshot_records(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    error = StorageReadUnavailable(
        "state/llm_deferred/blocked.json", TimeoutError("connection reset")
    )
    snapshot = DeferredSnapshot(
        [
            DeferredSnapshotEntry(
                key=error.key,
                last_modified=None,
                data=None,
                decoded=None,
                unavailable=error,
            )
        ]
    )
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda _storage, **_kwargs: snapshot
    )
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **_kw: 0,
    )

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    out = capsys.readouterr()
    assert "0 pending seen" in out.out
    assert "1 unavailable" in out.out
    assert f"key={error.key}" in out.err
    assert "reason=TimeoutError" in out.err


@pytest.mark.parametrize("reason", [None, "route_retired", "unadmissible"])
def test_sweep_recovers_terminal_and_malformed_dispatch_records(monkeypatch, capsys, reason):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handles = [_handle("recipe-502"), _handle("recipe-malformed")]
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot(handles),
    )
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **_kw: 0,
    )
    recovered = []
    monkeypatch.setattr(
        llm_deferred_sweep,
        "discard_terminal_failure",
        lambda _storage, _snapshot, handle, error, **kwargs: (
            recovered.append((handle.recipe_hash, type(error).__name__, kwargs.get("structural")))
            or 1
        ),
    )
    monkeypatch.setattr(llm_deferred_sweep, "schema_correction_attempted", lambda *_args: False)
    corrections = []
    events = []

    def _record_correction(_storage, handle, _error):
        events.append("marker")
        corrections.append(handle.recipe_hash)

    monkeypatch.setattr(
        llm_deferred_sweep,
        "record_schema_correction",
        _record_correction,
    )
    rewritten = []
    monkeypatch.setattr(
        llm_deferred_sweep,
        "write_deferred",
        lambda _storage, recipe_hash, handle: (
            events.append("write") or rewritten.append((recipe_hash, handle.ref))
        ),
    )

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, handle):
            if handle.recipe_hash == "recipe-502":
                raise LLMDispatchTerminalError(
                    "LLM dispatch poll returned HTTP 502",
                    terminal_reason=reason,
                    terminal_catalog_digest="catalog" if reason else None,
                )
            raise LLMStructuredOutputError(
                "structured dispatched response failed Pydantic validation"
            )

        def retry_malformed_dispatched(self, handle):
            return JobHandle(
                task=handle.task,
                recipe_hash=handle.recipe_hash,
                backend=handle.backend,
                ref="corrected:" + handle.recipe_hash,
                structured_output=handle.structured_output,
                model=handle.model,
            )

        def ack_dispatched_ref(self, _handle):
            events.append("ack")

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    out = capsys.readouterr()
    assert recovered == [("recipe-502", "LLMDispatchTerminalError", reason is not None)]
    assert corrections == ["recipe-malformed"]
    assert rewritten == [("recipe-malformed", "corrected:recipe-malformed")]
    assert events == ["write", "marker", "ack"]
    assert "2 failed (1 terminally recovered)" in out.out
    assert "submitted one schema correction" in out.err
    assert ("structurally blocked" in out.err) == (reason is not None)


def test_sweep_never_schema_corrects_an_upstream_error_passthrough(monkeypatch, capsys):
    """LLMUpstreamPassthroughError (Airforce's HTTP 200 body containing {"error": {"message":
    "the provider refused this request (HTTP 524)", ...}} when its own upstream times out) must
    route straight to discard_terminal_failure, exactly like LLMDispatchTerminalError -- never
    through retry_malformed_dispatched's "fix your JSON" corrective retry, which is nonsensical
    for a request the model never answered and would burn one of the bounded
    MAX_TERMINAL_FAILURE_RETRIES attempts on a retry that cannot possibly succeed."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot([_handle("recipe-airforce-524")]),
    )
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **_kw: 0,
    )
    monkeypatch.setattr(llm_deferred_sweep, "schema_correction_attempted", lambda *_args: False)
    recovered = []
    monkeypatch.setattr(
        llm_deferred_sweep,
        "discard_terminal_failure",
        lambda _storage, _snapshot, handle, error, **kwargs: (
            recovered.append((handle.recipe_hash, type(error).__name__, kwargs.get("exhausted")))
            or 1
        ),
    )

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, _handle):
            raise LLMUpstreamPassthroughError(
                "LLM dispatch result is a provider/gateway error passthrough, not a completion"
            )

        def retry_malformed_dispatched(self, _handle):
            raise AssertionError(
                "an upstream error passthrough must never trigger a schema-correction retry"
            )

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    out = capsys.readouterr()
    # exhausted is never passed by recover_terminal's LLMDispatchTerminalError branch (it relies
    # on discard_terminal_failure's own count>=MAX_TERMINAL_FAILURE_RETRIES check) -- matching
    # test_sweep_recovers_terminal_and_malformed_dispatch_records's LLMDispatchTerminalError case.
    assert recovered == [("recipe-airforce-524", "LLMUpstreamPassthroughError", None)]
    assert "1 failed (1 terminally recovered)" in out.out
    assert "submitted one schema correction" not in out.err


def test_sweep_exhausts_a_second_malformed_reply_without_submitting_another_correction(
    monkeypatch, capsys
):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: storage)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot([_handle("recipe-1")]),
    )
    monkeypatch.setattr(
        llm_deferred_sweep, "prune_expired_deferred_snapshot", lambda *_args, **_kwargs: 0
    )
    monkeypatch.setattr(llm_deferred_sweep, "schema_correction_attempted", lambda *_args: True)
    exhausted = []
    monkeypatch.setattr(
        llm_deferred_sweep,
        "discard_terminal_failure",
        lambda _storage, _snapshot, handle, _error, **kwargs: (
            exhausted.append((handle.recipe_hash, kwargs["exhausted"])) or 2
        ),
    )

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, _handle):
            raise LLMStructuredOutputError(
                "structured dispatched response failed Pydantic validation"
            )

        def retry_malformed_dispatched(self, _handle):
            raise AssertionError("a second malformed response must not be corrected again")

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    out = capsys.readouterr()
    assert exhausted == [("recipe-1", True)]
    assert "1 failed (1 terminally recovered)" in out.out
    assert "malformed correction exhausted" in out.err


def test_sweep_skips_same_capacity_cohort_after_no_fit(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **_kw: 0,
    )

    policy = LLMRequestPolicy(
        allowed_models=("gemini/gemini-3.1-flash-lite",), purpose="generic-llm-work"
    )
    handles = [
        JobHandle(
            task="tag",
            recipe_hash=f"recipe-{idx}",
            backend="litellm",
            ref=f"deferred:recipe-{idx}",
            structured_output="topic-tags",
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "meeting text"},), policy=policy
            ),
        )
        for idx in range(3)
    ]
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot(handles),
    )

    reconciled = []

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, handle):
            reconciled.append(handle.recipe_hash)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    assert reconciled == ["recipe-0"]
    out = capsys.readouterr()
    assert "1 still pending observations" in out.out
    assert "2 further record(s) skipped" in out.err


def test_sweep_skips_a_different_purpose_sharing_the_same_exhausted_route_pool(monkeypatch):
    """The capacity-exhaustion cache is keyed on the resolved route pool, not on
    (task, structured_output, purpose) -- a second feature drawing on the exact same
    ``allowed_models`` must benefit from the first feature's already-proven exhaustion instead of
    independently re-discovering it record by record."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **_kw: 0,
    )

    shared_models = ("gemini/gemini-3.1-flash-lite", "gemini/gemini-3.5-flash-lite")

    def _handle_for(recipe_hash, *, task, structured_output, purpose):
        policy = LLMRequestPolicy(allowed_models=shared_models, purpose=purpose)
        return JobHandle(
            task=task,
            recipe_hash=recipe_hash,
            backend="litellm",
            ref=f"deferred:{recipe_hash}",
            structured_output=structured_output,
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "meeting text"},), policy=policy
            ),
        )

    handles = [
        _handle_for(
            "recipe-tag", task="tag", structured_output="topic-tags", purpose="generic-llm-work"
        ),
        _handle_for(
            "recipe-classify",
            task="classify",
            structured_output="civic-platforms",
            purpose="civic-platforms",
        ),
    ]
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot(handles),
    )

    reconciled = []

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, handle):
            reconciled.append(handle.recipe_hash)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    # Only the first record (whichever feature it came from) pays for discovering the pool is
    # exhausted -- the second is skipped purely on the shared route pool, despite its different
    # task/structured_output/purpose.
    assert reconciled == ["recipe-tag"]


def test_sweep_does_not_skip_durable_topic_tag_submissions(monkeypatch):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda _storage, _snapshot, **_kw: 0,
    )
    policy = LLMRequestPolicy(
        allowed_models=("gemini/gemini-3.1-flash-lite",), purpose="topic-tags"
    )
    handles = [
        JobHandle(
            task="tag",
            recipe_hash=f"recipe-{idx}",
            backend="litellm",
            ref=f"deferred:recipe-{idx}",
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "meeting text"},), policy=policy
            ),
        )
        for idx in range(3)
    ]
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda _storage, **_kwargs: _snapshot(handles),
    )

    reconciled = []

    class FakeBackend:
        def __init__(self, *_args, **_kwargs):
            pass

        def reconcile(self, handle):
            assert handle.deferred_request.policy.queue_only is True
            reconciled.append(handle.recipe_hash)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", FakeBackend)

    assert llm_deferred_sweep.main([]) == 0
    assert reconciled == ["recipe-0", "recipe-1", "recipe-2"]


def test_capacity_signature_normalizes_none_allowed_models_to_every_route():
    handle = JobHandle(
        task="tag",
        recipe_hash="recipe-1",
        backend="litellm",
        ref="deferred:recipe-1",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "meeting text"},),
            policy=LLMRequestPolicy(allowed_models=None),
        ),
    )
    from citypods.compute.llm_policy import ROUTES

    signature = llm_deferred_sweep._capacity_signature(handle)
    assert signature == (frozenset(ROUTES), False)


def test_sweep_overrides_stale_deferred_deadline_for_retries():
    original = _handle("recipe-deadline")
    old_deadline = datetime(2026, 1, 1, tzinfo=UTC)
    sweep_deadline = datetime(2026, 7, 24, 12, tzinfo=UTC)
    original = JobHandle(
        **{
            **original.__dict__,
            "deferred_request": DeferredLLMRequest(
                messages=({"role": "user", "content": "meeting text"},),
                policy=LLMRequestPolicy(deadline_at=old_deadline),
            ),
        }
    )

    updated = llm_deferred_sweep._with_sweep_deadline(original, sweep_deadline)

    assert updated.deferred_request.policy.deadline_at == sweep_deadline
    assert original.deferred_request.policy.deadline_at == old_deadline


def test_sweep_upgrades_legacy_topic_tag_deferral_to_durable_queue():
    original = JobHandle(
        task="tag",
        recipe_hash="legacy-tag",
        backend="litellm",
        ref="deferred:legacy-tag",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "meeting text"},),
            policy=LLMRequestPolicy(
                purpose="topic-tags",
                deadline_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        ),
    )

    upgraded = llm_deferred_sweep._with_sweep_deadline(
        original, datetime(2026, 7, 24, 12, tzinfo=UTC)
    )

    assert upgraded.deferred_request.policy.queue_only is True
    assert upgraded.deferred_request.policy.deadline_at is None
    assert original.deferred_request.policy.queue_only is False


def test_sweep_upgrades_other_resumable_production_llm_work_but_not_city_onboarding():
    deadline = datetime(2026, 7, 24, 12, tzinfo=UTC)

    def handle(purpose: str) -> JobHandle:
        return JobHandle(
            task="agenda-item-extract",
            recipe_hash=purpose,
            backend="litellm",
            ref="deferred:" + purpose,
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "meeting text"},),
                policy=LLMRequestPolicy(purpose=purpose, deadline_at=deadline),
            ),
        )

    chapter = llm_deferred_sweep._with_sweep_deadline(handle("chapter-agenda"), deadline)
    city = llm_deferred_sweep._with_sweep_deadline(handle("city-onboarding"), deadline)

    assert chapter.deferred_request.policy.queue_only is True
    assert chapter.deferred_request.policy.deadline_at is None
    assert city.deferred_request.policy.queue_only is False
    assert city.deferred_request.policy.deadline_at == deadline


def test_sweep_batch_polls_v2_handles(monkeypatch):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(
        cas_capable=True,
        get_file=lambda *args, **kwargs: False,
        put_file=lambda *args, **kwargs: None,
        delete=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)

    v2_handle = JobHandle(
        task="tag",
        recipe_hash="v2-recipe",
        backend="llm-dispatch-v2",
        ref="j1",
    )
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda *_args, **_kwargs: _snapshot([v2_handle]),
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)

    poll_batch_called_with = []

    class MockBackend:
        def poll_batch(self, handles):
            poll_batch_called_with.extend(handles)
            return {h.ref: None for h in handles}

        def reconcile(self, handle):
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert len(poll_batch_called_with) == 1
    assert poll_batch_called_with[0].ref == "j1"


def test_sweep_does_not_advance_terminal_cursor_until_every_result_is_observable(monkeypatch):
    """A completed DO row must remain in the feed while its B2 result is still unavailable."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handle = JobHandle(
        task="tag", recipe_hash="terminal-recipe", backend="llm-dispatch-v2", ref="j1"
    )
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda *_args, **_kwargs: _snapshot([])
    )
    monkeypatch.setattr(llm_deferred_sweep, "look_up_v2_deferred_ref", lambda *_args: handle)
    monkeypatch.setattr(
        llm_deferred_sweep, "snapshot_deferred_handles", lambda *_args: _snapshot([handle])
    )
    monkeypatch.setattr(llm_deferred_sweep, "load_v2_terminal_cursor", lambda *_args: None)
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_args: None)
    written_cursors = []
    monkeypatch.setattr(
        llm_deferred_sweep,
        "write_v2_terminal_cursor",
        lambda _storage, cursor: written_cursors.append(cursor),
    )

    class MockBackend:
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def terminal_feed(self, _cursor):
            return {"terminals": [{"id": "j1"}], "cursor": {"updated_at": 1, "id": "j1"}}

        def poll_batch(self, _handles):
            return {"j1": None}

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert written_cursors == []


def test_sweep_skips_reconcile_for_all_handles_observed_by_batch_poll(monkeypatch):
    # Regression test for the singleton-poll storm: a successful batch poll is authoritative for
    # both completed and still-pending v2 handles.  Neither may immediately go through
    # reconcile(), or a sweep with N pending jobs becomes one batch request plus N singletons.
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(
        cas_capable=True,
        get_file=lambda *args, **kwargs: False,
        put_file=lambda *args, **kwargs: None,
        delete=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)

    resolved_handle = JobHandle(
        task="tag", recipe_hash="resolved-recipe", backend="llm-dispatch-v2", ref="resolved-id"
    )
    pending_handle = JobHandle(
        task="tag", recipe_hash="pending-recipe", backend="llm-dispatch-v2", ref="pending-id"
    )
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda *_args, **_kwargs: _snapshot([resolved_handle, pending_handle]),
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)

    reconciled_refs = []
    resolved_result = JobResult(task="tag", recipe_hash="resolved-recipe", output={"ok": True})

    class MockBackend:
        def poll_batch(self, handles):
            return {h.ref: (resolved_result if h.ref == "resolved-id" else None) for h in handles}

        def reconcile(self, handle):
            reconciled_refs.append(handle.ref)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    # The batch-resolved handle must NOT be reconciled again individually...
    assert "resolved-id" not in reconciled_refs
    # ...nor may the batch-observed-but-still-pending handle.
    assert "pending-id" not in reconciled_refs


def test_sweep_retries_large_unresolved_poll_set_as_one_batch(monkeypatch):
    """Any unresolved V2 set uses one recovery batch, not singleton polling."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(
        cas_capable=True,
        get_file=lambda *args, **kwargs: False,
        put_file=lambda *args, **kwargs: None,
        delete=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handles = [
        JobHandle(task="tag", recipe_hash=f"r-{index}", backend="llm-dispatch-v2", ref=f"j-{index}")
        for index in range(8)
    ]
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda *_args, **_kwargs: _snapshot(handles)
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda *_args, **_kwargs: 0,
    )

    poll_sizes = []
    reconciled_refs = []

    class MockBackend:
        def poll_batch(self, polled_handles):
            poll_sizes.append(len(polled_handles))
            if len(poll_sizes) == 1:
                return {handle.ref: None for handle in polled_handles[:2]}
            return {handle.ref: None for handle in polled_handles}

        def reconcile(self, handle):
            reconciled_refs.append(handle.ref)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert poll_sizes == [8, 6]
    assert reconciled_refs == []


def test_sweep_retries_small_unresolved_poll_set_as_one_batch(monkeypatch):
    """The old <=5 branch was the high-frequency singleton-poll regression."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handles = [
        JobHandle(task="tag", recipe_hash=f"r-{index}", backend="llm-dispatch-v2", ref=f"j-{index}")
        for index in range(3)
    ]
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda *_args, **_kwargs: _snapshot(handles)
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda *_args, **_kwargs: 0,
    )

    poll_sizes = []
    reconciled_refs = []

    class MockBackend:
        def poll_batch(self, polled_handles):
            poll_sizes.append(len(polled_handles))
            if len(poll_sizes) == 1:
                return {polled_handles[0].ref: None}
            return {handle.ref: None for handle in polled_handles}

        def reconcile(self, handle):
            reconciled_refs.append(handle.ref)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert poll_sizes == [3, 2]
    assert reconciled_refs == []


def test_sweep_leaves_twice_unobserved_v2_handles_for_the_next_cadence(monkeypatch, capsys):
    """A second unavailable batch remains pending; it must not fan out into singleton reads."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handles = [
        JobHandle(task="tag", recipe_hash=f"r-{index}", backend="llm-dispatch-v2", ref=f"j-{index}")
        for index in range(3)
    ]
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda *_args, **_kwargs: _snapshot(handles)
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda *_args, **_kwargs: 0,
    )

    poll_sizes = []
    reconciled_refs = []

    class MockBackend:
        def poll_batch(self, polled_handles):
            poll_sizes.append(len(polled_handles))
            return {}

        def reconcile(self, handle):
            reconciled_refs.append(handle.ref)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert poll_sizes == [3, 3]
    assert reconciled_refs == []
    assert '"v2_unobserved": 3' in capsys.readouterr().out


def test_sweep_batches_legacy_queue_only_v2_submissions(monkeypatch, capsys):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(cas_capable=True)
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handles = [
        JobHandle(
            task="tag",
            recipe_hash=f"r-{index}",
            backend="litellm",
            ref=f"deferred:r-{index}",
            structured_output="topic-tags",
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "meeting text"},),
                policy=LLMRequestPolicy(purpose="topic-tags"),
                output_token_budget=321,
            ),
        )
        for index in range(3)
    ]
    handles.append(
        JobHandle(
            task="moment-extraction",
            recipe_hash="old-moments",
            backend="llm-dispatch-v2",
            ref="deferred:old",
            deferred_request=DeferredLLMRequest(
                messages=(), policy=LLMRequestPolicy(queue_only=True), metadata_version=0
            ),
        )
    )
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda *_args, **_kwargs: _snapshot(handles)
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda *_args, **_kwargs: 0,
    )

    submitted = []
    reconciled = []

    class MockBackend:
        name = "litellm"
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def enqueue_batch(self, jobs):
            submitted.extend(jobs)
            return [
                JobHandle(
                    task=job.task,
                    recipe_hash=job.recipe_hash,
                    backend="llm-dispatch-v2",
                    ref=f"v2-{job.recipe_hash}",
                )
                for job in jobs
            ]

        def poll_batch(self, poll_handles):
            return {handle.ref: None for handle in poll_handles}

        def reconcile(self, handle):
            reconciled.append(handle.recipe_hash)
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    assert [job.recipe_hash for job in submitted] == ["r-0", "r-1", "r-2"]
    assert all(job.inputs["max_tokens"] == 321 for job in submitted)
    assert all(job.inputs["llm_policy"].queue_only for job in submitted)
    assert reconciled == []
    output = capsys.readouterr().out
    assert '"v1_dispatched": 0' in output
    assert '"legacy_replan_required": 1' in output


def test_sweep_does_not_retain_batch_poll_response_bodies_in_logs(monkeypatch, capsys):
    """Batch transport diagnostics identify the error type without retaining response content."""
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    fake_storage = SimpleNamespace(
        cas_capable=True,
        get_file=lambda *args, **kwargs: False,
        put_file=lambda *args, **kwargs: None,
        delete=lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: fake_storage)
    handle = JobHandle(
        task="tag", recipe_hash="sensitive-poll", backend="llm-dispatch-v2", ref="sensitive-id"
    )
    monkeypatch.setattr(
        llm_deferred_sweep,
        "load_deferred_snapshot",
        lambda *_args, **_kwargs: _snapshot([handle]),
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep,
        "prune_expired_deferred_snapshot",
        lambda *_args, **_kwargs: 0,
    )

    class MockBackend:
        def poll_batch(self, _handles):
            raise RuntimeError("sensitive upstream response body")

        def reconcile(self, _handle):
            return None

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    err = capsys.readouterr().err
    assert "RuntimeError" in err
    assert "sensitive upstream response body" not in err


def _queue_only_handle(index: int, purpose: str = "topic-tags") -> JobHandle:
    return JobHandle(
        task="tag",
        recipe_hash=f"r-{index}",
        backend="litellm",
        ref=f"deferred:r-{index}",
        structured_output="topic-tags",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "meeting text"},),
            policy=LLMRequestPolicy(purpose=purpose),
            output_token_budget=321,
        ),
    )


def _stub_sweep_environment(monkeypatch, handles):
    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    monkeypatch.setattr(
        llm_deferred_sweep,
        "make_storage",
        lambda *_args, **_kwargs: SimpleNamespace(cas_capable=True),
    )
    monkeypatch.setattr(
        llm_deferred_sweep, "load_deferred_snapshot", lambda *_args, **_kwargs: _snapshot(handles)
    )
    monkeypatch.setattr(llm_deferred_sweep, "prune_expired_failure_markers", lambda *_: None)
    monkeypatch.setattr(
        llm_deferred_sweep, "prune_expired_deferred_snapshot", lambda *_args, **_kwargs: 0
    )


def test_sweep_exits_non_zero_when_a_submission_is_rejected(monkeypatch, capsys):
    """A failed enqueue queued nothing, so no later run picks it up on its own.

    The sweep counted these into `failed`, printed a line, and still exited 0 -- the same silent
    failure the producer lanes were fixed for. The Worker's registration gate makes this reachable
    in production: a legacy record carrying the bare `topic-tags` purpose is upgraded to queue-only
    here (see `durable_purposes`) and rejected at ingress as `purpose_not_registered`.
    """
    _stub_sweep_environment(monkeypatch, [_queue_only_handle(index) for index in range(3)])

    class MockBackend:
        name = "litellm"
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def enqueue_batch(self, jobs):
            raise RuntimeError("purpose_not_registered")

        def poll_batch(self, poll_handles):
            return {handle.ref: None for handle in poll_handles}

        def reconcile(self, handle):  # pragma: no cover - the batch path handles every record
            raise AssertionError("a rejected submission must not fall through to reconcile()")

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 1
    captured = capsys.readouterr()
    assert '"submit_failed": 3' in captured.out
    assert "3 record(s) failed to submit" in captured.err
    # Still pending, not lost: a later sweep retries them.
    assert "they remain pending" in captured.err


@pytest.mark.parametrize(
    ("errors", "expected"),
    [
        (["quota", "quota", "quota"], 0),
        # One refusal for any other reason still needs a person.
        (["quota", "quota", "other"], 1),
    ],
)
def test_sweep_treats_a_used_up_daily_worker_allowance_as_deferred_not_failed(
    monkeypatch, capsys, errors, expected
):
    _stub_sweep_environment(monkeypatch, [_queue_only_handle(index) for index in range(3)])
    messages = {
        "quota": "HTTP 500: Exceeded allowed rows read or written in Durable Objects free tier.",
        "other": "HTTP 500: coordinator_error",
    }

    class MockBackend:
        name = "litellm"
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def enqueue_batch(self, jobs):
            return [RuntimeError(messages[kind]) for kind in errors]

        def poll_batch(self, poll_handles):
            return {handle.ref: None for handle in poll_handles}

        def reconcile(self, handle):  # pragma: no cover - the batch path handles every record
            raise AssertionError("a refused submission must not fall through to reconcile()")

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == expected
    out = capsys.readouterr().out
    assert "::warning title=LLM submissions deferred::" in out
    assert f'"submit_failed": {errors.count("other")}' in out


def test_sweep_retires_records_a_lane_registry_change_made_unadmissible(monkeypatch, capsys):
    """An unadmissible record is retired, not retried forever and not reported as failed.

    Live 2026-10-21: a model removed from `r6-moments` left 800 pre-change moment handles whose
    immutable policy capsules name it. Every sweep re-submitted the oldest 800 first, the Worker
    answered `model_not_in_lane` for each, and the run went red without ever draining them.
    Retirement removes them so the producer's next run re-plans the item under the current lane.
    """
    _stub_sweep_environment(monkeypatch, [_queue_only_handle(index) for index in range(3)])
    retired = []

    def _retire(storage, snapshot, handle, error, **_kwargs):
        retired.append((handle.recipe_hash, getattr(error, "reason", None)))
        snapshot.mark_terminal_failure(handle.recipe_hash)
        return 1

    monkeypatch.setattr(llm_deferred_sweep, "discard_terminal_failure", _retire)

    class MockBackend:
        name = "litellm"
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def enqueue_batch(self, jobs):
            return [LLMDispatchRejectedError("rejected", reason="model_not_in_lane") for _ in jobs]

        def poll_batch(self, poll_handles):
            return {handle.ref: None for handle in poll_handles}

        def reconcile(self, handle):  # pragma: no cover - every record is retired on submission
            raise AssertionError("a retired record must not fall through to reconcile()")

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    captured = capsys.readouterr()
    assert '"retired_unadmissible": 3' in captured.out
    assert '"submit_failed": 0' in captured.out
    assert "3 retired unadmissible" in captured.out
    assert [hash for hash, _reason in retired] == ["r-0", "r-1", "r-2"]
    assert {reason for _hash, reason in retired} == {"model_not_in_lane"}


def test_sweep_still_exits_zero_when_only_a_reconcile_fails(monkeypatch, capsys):
    """A reconcile failure is an ordinary per-record outcome for a reconciler, not a run failure.

    Exiting non-zero on `failed` as a whole would make this workflow permanently red on one bad
    payload, which is why the submission count is tracked separately from it.
    """
    # `r6-moments` is not in `durable_purposes`, so this record is not upgraded to queue-only and
    # takes the reconcile path rather than the batch-submission path.
    _stub_sweep_environment(monkeypatch, [_queue_only_handle(0, purpose="r6-moments")])

    class MockBackend:
        name = "litellm"
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")

        def enqueue_batch(self, jobs):  # pragma: no cover - nothing is queue-only here
            raise AssertionError("a non-durable purpose must not be submitted to the Worker")

        def poll_batch(self, poll_handles):
            return {handle.ref: None for handle in poll_handles}

        def reconcile(self, handle):
            raise RuntimeError("provider returned malformed JSON")

    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_, **__: MockBackend())

    assert llm_deferred_sweep.main([]) == 0
    captured = capsys.readouterr()
    assert '"failed": 1' in captured.out
    assert '"submit_failed": 0' in captured.out
    assert "failed to submit" not in captured.err


@pytest.mark.parametrize("replace_during_poll", [False, True])
def test_sweep_audits_stranded_handle_without_spending_retry(monkeypatch, replace_during_poll):
    from citypods.compute.llm import LLMDispatchMissingError
    from citypods.compute.llm_deferred import (
        DEFERRED_INDEX_V2_REF_PREFIX,
        deferred_failure_key,
        look_up_deferred,
        repair_deferred_index,
        write_deferred,
    )
    from tests._cas_fake import MemStorage

    storage = MemStorage()
    read_file = storage.get_file
    monkeypatch.setattr(storage, "get_file", lambda key, path, **_kw: read_file(key, path))
    handle = JobHandle(
        task="agenda-item-extract",
        recipe_hash="stranded",
        ref="old-ref",
        backend="llm-dispatch-v2",
        model="gemini/gemini-3.1-flash-lite",
    )
    write_deferred(storage, handle.recipe_hash, handle)
    repair_deferred_index(storage)
    # This terminal event was missed; the primary model index still names the pending recipe.
    storage.delete(f"{DEFERRED_INDEX_V2_REF_PREFIX}{handle.ref}.json")
    newer = replace(handle, ref="new-ref")
    polled = []

    class Backend:
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")
        name = "litellm"

        def terminal_feed(self, _cursor):
            return {"terminals": []}

        def poll_batch(self, handles):
            polled.extend(h.ref for h in handles)
            if replace_during_poll:
                write_deferred(storage, handle.recipe_hash, newer)
            return {h.ref: LLMDispatchMissingError("confirmed absent") for h in handles}

    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: storage)
    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_args, **_kwargs: Backend())
    assert llm_deferred_sweep.main([]) == 0
    assert polled == ["old-ref"]
    assert look_up_deferred(storage, handle.recipe_hash) == (newer if replace_during_poll else None)
    assert not storage.exists(deferred_failure_key(handle.recipe_hash))


def test_sweep_does_not_convert_result_storage_failure_into_provider_failure(monkeypatch):
    from citypods.compute.llm import LLMBackendError
    from citypods.compute.llm_deferred import (
        deferred_failure_key,
        look_up_deferred,
        repair_deferred_index,
        write_deferred,
    )
    from tests._cas_fake import MemStorage

    storage = MemStorage()
    read_file = storage.get_file
    monkeypatch.setattr(storage, "get_file", lambda key, path, **_kw: read_file(key, path))
    handle = JobHandle(
        task="tag",
        recipe_hash="unavailable-result",
        ref="live-ref",
        backend="llm-dispatch-v2",
        model="gemini/gemini-3.1-flash-lite",
    )
    write_deferred(storage, handle.recipe_hash, handle)
    repair_deferred_index(storage)

    class Backend:
        config = SimpleNamespace(dispatch_v2_url="https://dispatch.example")
        name = "litellm"

        def terminal_feed(self, _cursor):
            return {"terminals": [{"id": handle.ref}], "next_cursor": {"updated_at": 1, "id": "x"}}

        def poll_batch(self, handles):
            return {h.ref: LLMBackendError("B2 temporarily unavailable") for h in handles}

    monkeypatch.setattr(llm_deferred_sweep, "load_site_config", lambda *_: {"defaults": {}})
    monkeypatch.setattr(llm_deferred_sweep, "make_storage", lambda *_args, **_kwargs: storage)
    monkeypatch.setattr(llm_deferred_sweep, "LiteLLMBackend", lambda *_args, **_kwargs: Backend())
    assert llm_deferred_sweep.main([]) == 0
    assert look_up_deferred(storage, handle.recipe_hash) == handle
    assert not storage.exists(deferred_failure_key(handle.recipe_hash))


def test_sweep_registers_judge_contracts_in_a_fresh_process():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from scripts.llm_deferred_sweep import _register_known_contracts
from citypods.compute.structured import response_model
_register_known_contracts()
assert response_model('judge-answers-v1') is not None
assert response_model('judge-answers-v2') is not None
assert response_model('remedy-p3-body-decision-v1') is not None
assert response_model('agenda-chapter-title-equivalence') is not None
""",
        ],
        check=True,
    )


@pytest.mark.parametrize("purpose", ["r6-moments", "chapter-agenda", "city-onboarding"])
def test_deadline_adjustment_changes_only_policy_deadline_or_queue_mode(purpose):
    deferred = DeferredLLMRequest(
        messages=(),
        policy=LLMRequestPolicy(purpose=purpose),
        timeout=720,
        max_tokens_mode="route_max",
        output_token_budget=36864,
    )
    handle = JobHandle(
        task="tag",
        recipe_hash="deadline",
        backend="litellm",
        ref="deferred:x",
        deferred_request=deferred,
    )
    updated = llm_deferred_sweep._with_sweep_deadline(handle, datetime.now(UTC))
    assert replace(updated.deferred_request, policy=deferred.policy) == deferred
