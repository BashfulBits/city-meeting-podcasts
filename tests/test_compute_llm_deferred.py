import json
from datetime import UTC, datetime, timedelta
from threading import Event, Lock, Thread

import pytest

import citypods.compute.llm_deferred as llm_deferred
from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_budget import mutate_llm_budget
from citypods.compute.llm_deferred import (
    DEFAULT_FAILURE_MARKER_TTL_DAYS,
    DEFAULT_TTL_DAYS,
    DEFERRED_FAILURE_PREFIX,
    DEFERRED_INDEX_MIGRATION_KEY,
    DEFERRED_INDEX_PENDING_PREFIX,
    DEFERRED_INDEX_RECONCILE_PREFIX,
    DEFERRED_INDEX_V2_REF_PREFIX,
    DEFERRED_PREFIX,
    _indexed_listing,
    _load_snapshot_from_keys,
    _read_json,
    _write_json,
    clear_terminal_failure,
    deferred_failure_key,
    deferred_key,
    discard_completed_result,
    discard_deferred,
    discard_terminal_failure,
    iter_pending_deferred,
    list_pending_deferred,
    load_deferred_snapshot,
    look_up_deferred,
    look_up_v2_deferred_ref,
    prune_expired_deferred,
    prune_expired_deferred_snapshot,
    record_schema_correction,
    repair_deferred_index,
    schema_correction_attempted,
    snapshot_deferred_handles,
    terminal_failure_retry_allowed,
    write_deferred,
)
from citypods.compute.llm_policy import ROUTES, DeferredLLMRequest, LLMRequestPolicy
from citypods.storage import StorageReadUnavailable
from tests._cas_fake import MemStorage

NOW = datetime(2026, 7, 16, 12, tzinfo=UTC)


def test_deferred_key_is_scoped_under_the_prefix():
    assert deferred_key("recipe-1") == f"{DEFERRED_PREFIX}recipe-1.json"


def test_write_and_look_up_a_pending_handle_round_trips():
    storage = MemStorage()
    policy = LLMRequestPolicy(
        allowed_models=("deepseek/deepseek-v4-flash",),
        allow_paid=True,
        deadline_at=datetime(2026, 7, 20, tzinfo=UTC),
        purpose="test",
    )
    handle = JobHandle(
        task="tag",
        recipe_hash="recipe-1",
        backend="litellm",
        ref="deferred:recipe-1",
        structured_output="test-output",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},), policy=policy
        ),
    )
    write_deferred(storage, "recipe-1", handle)

    found = look_up_deferred(storage, "recipe-1")
    assert isinstance(found, JobHandle)
    assert found.recipe_hash == "recipe-1"
    assert found.structured_output == "test-output"
    assert found.deferred_request is not None
    assert found.deferred_request.messages == ({"role": "user", "content": "hi"},)
    assert found.deferred_request.policy == policy


def test_discard_and_redefer_same_record_are_serialized_by_the_r2_lock():
    class _BlockedCanonicalReadStorage(MemStorage):
        read_started = Event()
        allow_read = Event()
        block_reads = False

        def get_file(self, key, local_path):
            if self.block_reads and key == deferred_key("recipe-1"):
                self.read_started.set()
                assert self.allow_read.wait(timeout=2)
            return super().get_file(key, local_path)

    storage = _BlockedCanonicalReadStorage()
    write_deferred(storage, "recipe-1", _pending_handle("recipe-1"), now=NOW)
    storage.block_reads = True
    discard_result = []

    def discard() -> None:
        discard_result.append(
            discard_deferred(storage, "recipe-1", expected_ref="deferred:recipe-1")
        )

    discard_thread = Thread(target=discard)
    discard_thread.start()
    assert storage.read_started.wait(timeout=2)

    replacement = _pending_handle("recipe-1")
    replacement = JobHandle(**{**replacement.__dict__, "ref": "deferred:replacement"})
    write_thread = Thread(target=write_deferred, args=(storage, "recipe-1", replacement))
    write_thread.start()

    storage.allow_read.set()
    discard_thread.join(timeout=2)
    write_thread.join(timeout=2)
    assert not discard_thread.is_alive()
    assert not write_thread.is_alive()
    assert discard_result == [True]
    current = look_up_deferred(storage, "recipe-1")
    assert isinstance(current, JobHandle)
    assert current.ref == "deferred:replacement"


def test_discard_completed_result_removes_a_matching_completed_record():
    """write_deferred never downgrades a completed record, and enqueue_batch serves any
    look_up_deferred hit that is a JobResult straight back out without ever calling the LLM
    again -- so a caller whose own downstream validation rejects a completed result must be able
    to delete it, or a retry under the same (content-addressed) recipe can never actually
    happen."""
    storage = MemStorage()
    result = JobResult(task="tag", recipe_hash="recipe-1", output={"bad": "truncated"}, model="m")
    write_deferred(storage, "recipe-1", result)
    assert look_up_deferred(storage, "recipe-1") == result

    assert discard_completed_result(storage, "recipe-1", result) is True
    assert look_up_deferred(storage, "recipe-1") is None


def test_discard_completed_result_is_a_noop_for_pending_or_missing_records():
    storage = MemStorage()

    # No record at all.
    result = JobResult(task="tag", recipe_hash="recipe-1", output={}, model="m")
    assert discard_completed_result(storage, "recipe-1", result) is False

    # A pending (not yet completed) record must never be discarded by this path -- that is
    # discard_deferred's job, and requires the job to actually be cancelled first.
    write_deferred(storage, "recipe-2", _pending_handle("recipe-2"))
    pending_result = JobResult(task="tag", recipe_hash="recipe-2", output={}, model="m")
    assert discard_completed_result(storage, "recipe-2", pending_result) is False
    assert isinstance(look_up_deferred(storage, "recipe-2"), JobHandle)


def test_discard_completed_result_leaves_a_newer_or_different_record_untouched():
    """A caller's validation of a stale read must never clobber a newer write for the same
    recipe -- the compare-and-delete guard other discard helpers in this module already use
    (discard_deferred's expected_ref, discard_terminal_failure's snapshot equality check)."""
    storage = MemStorage()
    original = JobResult(task="tag", recipe_hash="recipe-1", output={"bad": "truncated"}, model="m")
    write_deferred(storage, "recipe-1", original)

    # A different completed result was written for the same recipe in the meantime (e.g. a
    # concurrent producer, or a later good retry) -- the caller's stale `original` must not
    # discard it.
    replacement = JobResult(task="tag", recipe_hash="recipe-1", output={"good": True}, model="m")
    write_deferred(storage, "recipe-1", replacement)

    assert discard_completed_result(storage, "recipe-1", original) is False
    assert look_up_deferred(storage, "recipe-1") == replacement


def test_pending_records_index_both_live_route_consumers_without_shared_bucket_writes():
    storage = MemStorage()
    models = ("gemini/gemini-3.1-flash-lite", "gemini/gemini-3.5-flash-lite")
    for task, recipe_hash, purpose in (
        ("tag", "tag-recipe", "topic-tags"),
        ("classify", "classify-recipe", "classify-civic-platforms"),
    ):
        handle = _pending_handle(recipe_hash)
        handle = JobHandle(
            **{
                **handle.__dict__,
                "task": task,
                "deferred_request": DeferredLLMRequest(
                    messages=handle.deferred_request.messages,
                    policy=LLMRequestPolicy(allowed_models=models, purpose=purpose),
                ),
            }
        )
        write_deferred(storage, recipe_hash, handle, now=NOW)

    assert set(storage.keys(DEFERRED_INDEX_PENDING_PREFIX)) == {
        f"{DEFERRED_INDEX_PENDING_PREFIX}{model}/{recipe}.json"
        for model in models
        for recipe in ("tag-recipe", "classify-recipe")
    }


def test_completion_removes_old_route_pointers_after_canonical_write():
    storage = MemStorage()
    write_deferred(
        storage,
        "recipe-1",
        _pending_handle("recipe-1"),
        now=NOW,
    )
    assert storage.keys(DEFERRED_INDEX_PENDING_PREFIX)
    write_deferred(
        storage,
        "recipe-1",
        JobResult(task="tag", recipe_hash="recipe-1", output={}, model="m"),
        now=NOW,
    )
    assert storage.keys(DEFERRED_INDEX_PENDING_PREFIX) == []


def test_v2_handle_has_a_job_ref_pointer_and_direct_work_has_a_reconcile_pointer():
    storage = MemStorage()
    v2_handle = JobHandle(
        task="tag",
        recipe_hash="v2-recipe",
        backend="llm-dispatch-v2",
        ref="v2-job-id",
    )
    direct_handle = _pending_handle("direct-recipe")
    write_deferred(storage, v2_handle.recipe_hash, v2_handle, now=NOW)
    write_deferred(storage, direct_handle.recipe_hash, direct_handle, now=NOW)

    assert storage.keys(DEFERRED_INDEX_V2_REF_PREFIX) == [
        f"{DEFERRED_INDEX_V2_REF_PREFIX}v2-job-id.json"
    ]
    assert storage.keys(DEFERRED_INDEX_RECONCILE_PREFIX) == [
        f"{DEFERRED_INDEX_RECONCILE_PREFIX}direct-recipe.json"
    ]
    assert look_up_v2_deferred_ref(storage, "v2-job-id") == v2_handle

    snapshot = snapshot_deferred_handles(storage, [v2_handle])
    assert list(snapshot.pending()) == [v2_handle]


def test_terminal_failure_removes_pending_handle_and_keeps_bounded_retry_audit():
    storage = MemStorage()
    handle = _pending_handle("recipe-terminal")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    snapshot = load_deferred_snapshot(storage, now=NOW)

    from citypods.compute.llm import LLMDispatchTerminalError

    for attempt in range(1, 4):
        if attempt > 1:
            write_deferred(storage, handle.recipe_hash, handle, now=NOW)
            snapshot = load_deferred_snapshot(storage, now=NOW)
        assert (
            discard_terminal_failure(
                storage,
                snapshot,
                handle,
                LLMDispatchTerminalError("LLM dispatch poll returned HTTP 502 (upstream_error)"),
                now=NOW,
            )
            == attempt
        )
        assert look_up_deferred(storage, handle.recipe_hash) is None
        assert list(snapshot.pending()) == []

    assert terminal_failure_retry_allowed(storage, handle.recipe_hash) is False
    assert storage.keys(DEFERRED_FAILURE_PREFIX) == [deferred_failure_key(handle.recipe_hash)]


def test_schema_correction_marker_is_retryable_until_a_second_malformed_reply_exhausts_it():
    storage = MemStorage()
    handle = _pending_handle("recipe-schema")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    snapshot = load_deferred_snapshot(storage, now=NOW)
    from citypods.compute.llm import LLMStructuredOutputError

    error = LLMStructuredOutputError("structured dispatched response failed Pydantic validation")
    record_schema_correction(storage, handle, error, now=NOW)
    assert schema_correction_attempted(storage, handle.recipe_hash) is True
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash) is True

    discard_terminal_failure(storage, snapshot, handle, error, exhausted=True, now=NOW)
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash) is False
    assert clear_terminal_failure(storage, handle.recipe_hash) is True
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash) is True


def test_failure_markers_keep_only_the_allowlisted_text_free_diagnostic():
    from citypods.compute.llm import LLMStructuredOutputError

    storage = MemStorage()
    handle = _pending_handle("recipe-diagnostic")
    error = LLMStructuredOutputError(
        "structured dispatched response failed Pydantic validation",
        diagnostic={
            "stage": "json",
            "finish_reason": "length",
            "completion_tokens": 900,
            "content_chars": 4000,
            "ends_closed": False,
            "validation_errors": [{"loc": ["tags", 0, "id"], "type": "missing"}],
            "model_text": "must not be stored",
        },
    )
    record_schema_correction(storage, handle, error, now=NOW)
    marker = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    assert marker["diagnostic"] == {
        "stage": "json",
        "finish_reason": "length",
        "completion_tokens": 900,
        "content_chars": 4000,
        "ends_closed": False,
        "validation_errors": [{"loc": ["tags", 0, "id"], "type": "missing"}],
    }
    plain = _pending_handle("recipe-plain")
    record_schema_correction(storage, plain, RuntimeError("no diagnostic"), now=NOW)
    assert "diagnostic" not in _read_json(storage, deferred_failure_key(plain.recipe_hash))


def test_repair_prunes_only_expired_terminal_failure_markers():
    storage = MemStorage()
    old_handle = _pending_handle("old-failure")
    fresh_handle = _pending_handle("fresh-failure")
    record_schema_correction(
        storage,
        old_handle,
        RuntimeError("old terminal failure"),
        now=NOW - timedelta(days=DEFAULT_FAILURE_MARKER_TTL_DAYS + 1),
    )
    record_schema_correction(storage, fresh_handle, RuntimeError("fresh terminal failure"), now=NOW)
    _write_json(storage, deferred_failure_key("unparseable"), b"{not json")

    assert repair_deferred_index(storage, now=NOW) == 0
    assert storage.keys(DEFERRED_FAILURE_PREFIX) == [
        deferred_failure_key("fresh-failure"),
        deferred_failure_key("unparseable"),
    ]


def test_a_retry_narrowing_the_candidate_models_drops_only_the_stale_pointer():
    """Regression for the crash-safety fix: pointers common to both the old and new model set are
    left alone (never deleted then immediately recreated), and only the pointer for a model that's
    no longer a candidate is removed. New-then-canonical-then-stale-delete ordering means a crash
    at any point during this call never leaves the still-pending record with zero pointers."""
    storage = MemStorage()
    kept_model, dropped_model = ("gemini/gemini-3.1-flash-lite", "gemini/gemini-3.5-flash-lite")
    write_deferred(
        storage,
        "recipe-1",
        JobHandle(
            task="tag",
            recipe_hash="recipe-1",
            backend="litellm",
            ref="deferred:recipe-1",
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "hi"},),
                policy=LLMRequestPolicy(allowed_models=(kept_model, dropped_model)),
            ),
        ),
        now=NOW,
    )
    assert set(storage.keys(DEFERRED_INDEX_PENDING_PREFIX)) == {
        f"{DEFERRED_INDEX_PENDING_PREFIX}{kept_model}/recipe-1.json",
        f"{DEFERRED_INDEX_PENDING_PREFIX}{dropped_model}/recipe-1.json",
    }

    write_deferred(
        storage,
        "recipe-1",
        JobHandle(
            task="tag",
            recipe_hash="recipe-1",
            backend="litellm",
            ref="deferred:recipe-1",
            model=kept_model,
        ),
        now=NOW,
    )

    assert set(storage.keys(DEFERRED_INDEX_PENDING_PREFIX)) == {
        f"{DEFERRED_INDEX_PENDING_PREFIX}{kept_model}/recipe-1.json"
    }


def test_repair_marks_migration_and_indexed_snapshot_rechecks_canonical_records():
    storage = MemStorage()
    write_deferred(storage, "pending-1", _pending_handle("pending-1"), now=NOW)
    write_deferred(
        storage,
        "completed-1",
        JobResult(task="tag", recipe_hash="completed-1", output={}, model="m"),
        now=NOW,
    )

    assert repair_deferred_index(storage, now=NOW) == 2
    assert storage.exists(DEFERRED_INDEX_MIGRATION_KEY)
    snapshot = load_deferred_snapshot(storage, now=NOW)
    assert [handle.recipe_hash for handle in snapshot.pending()] == ["pending-1"]
    assert len(snapshot.entries) == 1


def test_snapshot_reads_canonical_records_concurrently_and_preserves_listing_order(monkeypatch):
    release_reads = Event()
    two_reads_started = Event()
    active_reads = 0
    max_active_reads = 0
    lock = Lock()

    def fake_read(_storage, key, **_kwargs):
        nonlocal active_reads, max_active_reads
        with lock:
            active_reads += 1
            max_active_reads = max(max_active_reads, active_reads)
            if active_reads >= 2:
                two_reads_started.set()
        assert release_reads.wait(timeout=1)
        with lock:
            active_reads -= 1
        return {
            "status": "pending",
            "task": "tag",
            "recipe_hash": key,
            "backend": "litellm",
            "ref": key,
        }

    monkeypatch.setattr(llm_deferred, "_read_json", fake_read)
    result = []
    reader = Thread(
        target=lambda: result.append(
            _load_snapshot_from_keys(
                None,
                [("recipe-a", NOW), ("recipe-b", NOW), ("recipe-c", NOW)],
                read_workers=2,
            )
        )
    )
    reader.start()
    assert two_reads_started.wait(timeout=1)
    release_reads.set()
    reader.join(timeout=1)

    assert not reader.is_alive()
    assert max_active_reads == 2
    assert [entry.key for entry in result[0].entries] == ["recipe-a", "recipe-b", "recipe-c"]
    assert result[0].listed_count == 3
    assert result[0].omitted_count == 0


def test_snapshot_stops_admitting_reads_after_its_deadline():
    snapshot = _load_snapshot_from_keys(
        None,
        [("recipe-a", NOW), ("recipe-b", NOW)],
        deadline_at=datetime.now(UTC) - timedelta(seconds=1),
    )

    assert snapshot.entries == []
    assert snapshot.listed_count == 2
    assert snapshot.omitted_count == 2
    assert snapshot.deadline_reached


def test_snapshot_does_not_report_a_signal_stop_as_a_deadline():
    snapshot = _load_snapshot_from_keys(
        None,
        [("recipe-a", NOW)],
        deadline_at=datetime.now(UTC) + timedelta(minutes=1),
        should_stop=lambda: True,
    )

    assert snapshot.entries == []
    assert snapshot.omitted_count == 1
    assert not snapshot.deadline_reached


def test_snapshot_polls_stop_signal_while_waiting_for_deadline_bound_reads(monkeypatch):
    read_started = Event()
    release_read = Event()
    stop_requested = Event()

    def blocking_read(_storage, _key, **_kwargs):
        read_started.set()
        assert release_read.wait(timeout=3)
        return None

    monkeypatch.setattr(llm_deferred, "_read_json", blocking_read)
    result = []
    reader = Thread(
        target=lambda: result.append(
            _load_snapshot_from_keys(
                None,
                [("recipe-a", NOW)],
                deadline_at=datetime.now(UTC) + timedelta(minutes=1),
                should_stop=stop_requested.is_set,
            )
        )
    )
    reader.start()
    assert read_started.wait(timeout=1)
    stop_requested.set()
    reader.join(timeout=2)
    release_read.set()

    assert not reader.is_alive()
    assert result[0].entries == []
    assert not result[0].deadline_reached


def test_repair_does_not_mark_migration_when_a_canonical_read_is_unavailable():
    class _UnavailableStorage(MemStorage):
        unavailable_key = None

        def get_file(self, key, local_path):
            if key == self.unavailable_key:
                raise StorageReadUnavailable(key, TimeoutError("connection reset"))
            return super().get_file(key, local_path)

    storage = _UnavailableStorage()
    write_deferred(storage, "good", _pending_handle("good"), now=NOW)
    write_deferred(storage, "unavailable", _pending_handle("unavailable"), now=NOW)
    storage.unavailable_key = deferred_key("unavailable")
    unavailable = []

    assert repair_deferred_index(storage, now=NOW, unavailable=unavailable) == 1
    assert not storage.exists(DEFERRED_INDEX_MIGRATION_KEY)
    assert [error.key for error in unavailable] == [deferred_key("unavailable")]

    snapshot = load_deferred_snapshot(storage, now=NOW)
    assert [handle.recipe_hash for handle in snapshot.pending()] == ["good"]
    assert [error.key for error in snapshot.unavailable_reads] == [deferred_key("unavailable")]


def test_indexed_listing_skips_a_model_partition_that_is_out_of_capacity():
    storage = MemStorage()
    blocked_model, open_model = ("gemini/gemini-3.1-flash-lite", "gemini/gemini-3.5-flash-lite")
    for recipe_hash, model in (("r-blocked", blocked_model), ("r-open", open_model)):
        write_deferred(
            storage,
            recipe_hash,
            JobHandle(
                task="tag",
                recipe_hash=recipe_hash,
                backend="litellm",
                ref=f"deferred:{recipe_hash}",
                model=model,
            ),
            now=NOW,
        )
    mutate_llm_budget(
        storage,
        lambda budget, now: budget.block(
            blocked_model, until=now + timedelta(days=1), route=ROUTES[blocked_model], now=now
        ),
        now=NOW,
    )

    listing = _indexed_listing(storage, now=NOW)

    assert {key for key, _ in listing} == {
        f"{DEFERRED_INDEX_PENDING_PREFIX}{open_model}/r-open.json"
    }


def test_repair_deletes_an_orphan_pointer_not_backed_by_any_canonical_record():
    storage = MemStorage()
    write_deferred(storage, "pending-1", _pending_handle("pending-1"), now=NOW)
    model = next(iter(ROUTES))
    orphan_key = f"{DEFERRED_INDEX_PENDING_PREFIX}{model}/never-written.json"
    _write_json(storage, orphan_key, b'{"recipe_hash": "never-written"}\n')

    assert repair_deferred_index(storage, now=NOW) == 1
    remaining = set(storage.keys(DEFERRED_INDEX_PENDING_PREFIX))
    assert orphan_key not in remaining
    assert any(key.endswith("/pending-1.json") for key in remaining)


def test_write_and_look_up_a_completed_result_round_trips():
    storage = MemStorage()
    result = JobResult(
        task="tag",
        recipe_hash="recipe-1",
        output={"choices": []},
        model="gemini/gemini-3-flash-preview",
    )
    write_deferred(storage, "recipe-1", result)

    found = look_up_deferred(storage, "recipe-1")
    assert isinstance(found, JobResult)
    assert found.output == {"choices": []}
    assert found.model == "gemini/gemini-3-flash-preview"


def test_look_up_missing_recipe_hash_returns_none():
    storage = MemStorage()
    assert look_up_deferred(storage, "never-written") is None


def test_read_json_propagates_non_transient_storage_errors():
    class _BrokenStorage(MemStorage):
        def get_file(self, key, local_path):
            raise PermissionError(f"permission denied for {key}")

    with pytest.raises(PermissionError, match="permission denied"):
        _read_json(_BrokenStorage(), deferred_key("forbidden"))


def test_a_completed_record_is_never_downgraded_back_to_pending():
    storage = MemStorage()
    write_deferred(
        storage,
        "recipe-1",
        JobResult(task="tag", recipe_hash="recipe-1", output={"done": True}, model="m"),
    )
    stale_handle = JobHandle(
        task="tag",
        recipe_hash="recipe-1",
        backend="litellm",
        ref="deferred:recipe-1",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},), policy=LLMRequestPolicy()
        ),
    )
    write_deferred(storage, "recipe-1", stale_handle)

    found = look_up_deferred(storage, "recipe-1")
    assert isinstance(found, JobResult)
    assert found.output == {"done": True}


def test_iter_pending_deferred_yields_oldest_last_modified_first():
    """Ordering follows ``last_modified`` (free from the listing, no body read needed), not the
    backend's raw listing order (typically lexicographic by key) -- otherwise a capacity-limited
    run spends its budget on an arbitrary subset instead of whichever records have gone longest
    without a successful attempt."""
    recipe_hashes_oldest_to_newest = ["z-record", "m-record", "a-record"]
    timestamps = {
        "z-record": datetime(2026, 1, 1, tzinfo=UTC),
        "m-record": datetime(2026, 3, 1, tzinfo=UTC),
        "a-record": datetime(2026, 6, 1, tzinfo=UTC),
    }

    class _ReorderedStorage(MemStorage):
        def list_objects(self, prefix=""):
            for recipe_hash, ts in timestamps.items():
                key = deferred_key(recipe_hash)
                if key.startswith(prefix):
                    yield key, ts

    storage = _ReorderedStorage()
    for recipe_hash in timestamps:
        write_deferred(
            storage,
            recipe_hash,
            JobHandle(
                task="tag",
                recipe_hash=recipe_hash,
                backend="litellm",
                ref=f"deferred:{recipe_hash}",
                deferred_request=DeferredLLMRequest(
                    messages=({"role": "user", "content": "hi"},), policy=LLMRequestPolicy()
                ),
            ),
        )

    ordered = [handle.recipe_hash for handle in iter_pending_deferred(storage)]
    assert ordered == recipe_hashes_oldest_to_newest


def test_snapshot_reads_each_registry_record_once_and_prune_reuses_it():
    class _CountingStorage(MemStorage):
        list_calls = 0

        def list_objects(self, prefix=""):
            self.list_calls += 1
            yield from super().list_objects(prefix)

    storage = _CountingStorage()
    for recipe_hash in ("pending-1", "completed-1", "expired-1"):
        write_deferred(storage, recipe_hash, _pending_handle(recipe_hash), now=NOW)
    write_deferred(
        storage,
        "completed-1",
        JobResult(task="tag", recipe_hash="completed-1", output={}, model="m"),
        now=NOW,
    )
    storage.class_a = storage.class_b = storage.list_calls = 0

    snapshot = load_deferred_snapshot(storage)
    assert storage.list_calls == 1
    assert storage.class_b == 3

    prune_expired_deferred_snapshot(
        storage, snapshot, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1)
    )
    # Pruning uses the decoded snapshot; it only rereads expiry candidates for a conflict-safe
    # compare, never listing the registry or downloading non-expired records again.
    assert storage.list_calls == 1
    assert storage.class_b == 6


def test_snapshot_skips_unavailable_record_and_reports_its_key():
    class _UnavailableStorage(MemStorage):
        unavailable_key = None

        def get_file(self, key, local_path):
            if key == self.unavailable_key:
                raise StorageReadUnavailable(key, TimeoutError("connection reset"))
            return super().get_file(key, local_path)

    storage = _UnavailableStorage()
    write_deferred(storage, "good", _pending_handle("good"), now=NOW)
    write_deferred(storage, "unavailable", _pending_handle("unavailable"), now=NOW)
    storage.unavailable_key = deferred_key("unavailable")

    snapshot = load_deferred_snapshot(storage)

    assert [handle.recipe_hash for handle in snapshot.pending()] == ["good"]
    assert [error.key for error in snapshot.unavailable_reads] == [deferred_key("unavailable")]


def test_iter_pending_deferred_skips_unavailable_record_and_collects_error():
    class _UnavailableStorage(MemStorage):
        blocked = False

        def get_file(self, key, local_path):
            if self.blocked and key == deferred_key("unavailable"):
                raise StorageReadUnavailable(key, TimeoutError("connection reset"))
            return super().get_file(key, local_path)

    storage = _UnavailableStorage()
    write_deferred(storage, "good", _pending_handle("good"), now=NOW)
    write_deferred(storage, "unavailable", _pending_handle("unavailable"), now=NOW)
    storage.blocked = True
    unavailable = []

    found = list(iter_pending_deferred(storage, unavailable=unavailable))

    assert [handle.recipe_hash for handle in found] == ["good"]
    assert [error.key for error in unavailable] == [deferred_key("unavailable")]


def test_snapshot_prune_does_not_delete_a_record_changed_after_snapshot():
    storage = MemStorage()
    write_deferred(storage, "recipe-1", _pending_handle("recipe-1"), now=NOW)
    snapshot = load_deferred_snapshot(storage)

    # A later completion wins over the stale pending snapshot.
    write_deferred(
        storage,
        "recipe-1",
        JobResult(task="tag", recipe_hash="recipe-1", output={"done": True}, model="m"),
        now=NOW + timedelta(days=1),
    )

    deleted = prune_expired_deferred_snapshot(
        storage, snapshot, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1)
    )
    assert deleted == 0
    assert isinstance(look_up_deferred(storage, "recipe-1"), JobResult)


def test_list_pending_deferred_returns_only_pending_records():
    storage = MemStorage()
    write_deferred(
        storage,
        "completed-1",
        JobResult(task="tag", recipe_hash="completed-1", output={}, model="m"),
    )
    pending_handle = JobHandle(
        task="tag",
        recipe_hash="pending-1",
        backend="litellm",
        ref="deferred:pending-1",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},),
            policy=LLMRequestPolicy(deadline_at=datetime.now(UTC) + timedelta(days=3)),
        ),
    )
    write_deferred(storage, "pending-1", pending_handle)
    dispatch_handle = JobHandle(
        task="tag",
        recipe_hash="pending-2",
        backend="litellm",
        ref="/v1/requests/chatcmpl-1",
        model="openai/gpt-oss-120b",
        owner="pending-2",
        input_per_token=0.0,
        output_per_token=0.0,
    )
    write_deferred(storage, "pending-2", dispatch_handle)

    pending = {handle.recipe_hash: handle for handle in list_pending_deferred(storage)}
    assert set(pending) == {"pending-1", "pending-2"}
    assert pending["pending-1"].deferred_request is not None
    # A genuine in-flight dispatch handle has no deferred_request -- reconcile() must route it
    # through the real URL-polling path, not re-run selection.
    assert pending["pending-2"].deferred_request is None
    assert pending["pending-2"].model == "openai/gpt-oss-120b"
    assert pending["pending-2"].owner == "pending-2"


def _pending_handle(recipe_hash: str, *, deadline_at: datetime | None = None) -> JobHandle:
    return JobHandle(
        task="tag",
        recipe_hash=recipe_hash,
        backend="litellm",
        ref=f"deferred:{recipe_hash}",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},),
            policy=LLMRequestPolicy(deadline_at=deadline_at),
        ),
    )


def test_write_deferred_preserves_created_at_across_redefers():
    """Observed indirectly through TTL behavior: if a re-defer incorrectly reset `created_at` to
    the second write's time, the record would survive an extra 5 days past the default TTL."""
    storage = MemStorage()
    write_deferred(storage, "recipe-1", _pending_handle("recipe-1"), now=NOW)
    write_deferred(storage, "recipe-1", _pending_handle("recipe-1"), now=NOW + timedelta(days=5))

    # 39 days after the *original* write, but only 34 days after the re-defer.
    deleted = prune_expired_deferred(storage, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1))
    assert deleted == 1
    assert look_up_deferred(storage, "recipe-1") is None


def test_prune_expired_deferred_leaves_fresh_records_alone():
    storage = MemStorage()
    write_deferred(storage, "recipe-1", _pending_handle("recipe-1"), now=NOW)
    deleted = prune_expired_deferred(storage, now=NOW + timedelta(days=1))
    assert deleted == 0
    assert look_up_deferred(storage, "recipe-1") is not None


def test_prune_expired_deferred_deletes_past_the_default_ttl():
    storage = MemStorage()
    write_deferred(storage, "recipe-1", _pending_handle("recipe-1"), now=NOW)
    deleted = prune_expired_deferred(storage, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1))
    assert deleted == 1
    assert look_up_deferred(storage, "recipe-1") is None


def test_prune_expired_deferred_never_deletes_before_a_longer_caller_deadline():
    """A caller waiting out something like a monthly cost cap may set a deadline longer than the
    default TTL -- that must win, or the request silently vanishes before it can ever complete."""
    storage = MemStorage()
    long_deadline = NOW + timedelta(days=60)
    write_deferred(
        storage, "recipe-1", _pending_handle("recipe-1", deadline_at=long_deadline), now=NOW
    )

    # Past the default 38-day TTL, but not yet past the caller's own 60-day deadline.
    deleted = prune_expired_deferred(storage, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1))
    assert deleted == 0
    assert look_up_deferred(storage, "recipe-1") is not None

    deleted = prune_expired_deferred(storage, now=long_deadline + timedelta(days=1))
    assert deleted == 1
    assert look_up_deferred(storage, "recipe-1") is None


def test_prune_expired_deferred_also_cleans_up_completed_records():
    storage = MemStorage()
    write_deferred(
        storage,
        "recipe-1",
        JobResult(task="tag", recipe_hash="recipe-1", output={}, model="m"),
        now=NOW,
    )
    deleted = prune_expired_deferred(storage, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1))
    assert deleted == 1
    assert look_up_deferred(storage, "recipe-1") is None


def test_full_snapshot_pruning_reaches_completed_records_after_index_migration():
    storage = MemStorage()
    write_deferred(
        storage,
        "recipe-1",
        JobResult(task="tag", recipe_hash="recipe-1", output={}, model="m"),
        now=NOW,
    )
    _write_json(storage, DEFERRED_INDEX_MIGRATION_KEY, b'{"version": 2}\n')

    # Completed records have no pending/reconcile pointer, so the ordinary indexed snapshot does
    # not see this record. The maintenance full snapshot does, and the TTL pass removes it.
    assert list(load_deferred_snapshot(storage, reconcile_only=True).entries) == []
    full_snapshot = load_deferred_snapshot(storage, include_ineligible=True)
    assert len(full_snapshot.entries) == 1
    assert (
        prune_expired_deferred_snapshot(
            storage, full_snapshot, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1)
        )
        == 1
    )
    assert look_up_deferred(storage, "recipe-1") is None


def test_prune_releases_the_ledger_reservation_of_an_abandoned_dispatch_handle():
    """A genuine Mistral dispatch handle (no `deferred_request`) that's still `pending` past its
    38-day TTL means the Worker never produced a terminal response -- its ledger reservation would
    otherwise sit in `inflight` forever (a window rollover never clears it, only settle/release
    does), so pruning the registry record must also release the reservation it represents."""
    from citypods.compute.llm_budget import load_llm_budget_cas, mutate_llm_budget
    from citypods.compute.llm_policy import ROUTES

    storage = MemStorage()
    route = ROUTES["openai/gpt-oss-120b"]
    mutate_llm_budget(
        storage,
        lambda budget, attempt_now: budget.reserve(
            "owner-1", route.model, route=route, requests=1, tokens=10, cost=0.0, now=attempt_now
        ),
        now=NOW,
    )
    budget, _ = load_llm_budget_cas(storage)
    assert "owner-1" in budget.routes[route.route_id or route.model].inflight

    dispatch_handle = JobHandle(
        task="tag",
        recipe_hash="recipe-1",
        backend="litellm",
        ref="/v1/requests/chatcmpl-1",
        model=route.model,
        owner="owner-1",
        input_per_token=0.0,
        output_per_token=0.0,
    )
    write_deferred(storage, "recipe-1", dispatch_handle, now=NOW)

    deleted = prune_expired_deferred(storage, now=NOW + timedelta(days=DEFAULT_TTL_DAYS + 1))
    assert deleted == 1
    assert look_up_deferred(storage, "recipe-1") is None

    budget, _ = load_llm_budget_cas(storage)
    assert "owner-1" not in budget.routes[route.route_id or route.model].inflight


def test_look_up_deferred_tolerates_a_malformed_record_instead_of_raising():
    """A corrupt record (missing a required field, e.g. from a partial write or a future schema
    change) must not raise -- it must be treated as absent, the same as a missing key, so one bad
    record can't take down a caller iterating the whole registry (the sweep)."""
    storage = MemStorage()
    _write_raw(storage, "recipe-1", {"status": "pending"})  # missing task/recipe_hash
    _write_raw(storage, "recipe-2", {"status": "completed"})  # missing task/recipe_hash
    _write_raw(storage, "recipe-3", {"status": "pending", "task": "tag", "recipe_hash": "recipe-3"})

    assert look_up_deferred(storage, "recipe-1") is None
    assert look_up_deferred(storage, "recipe-2") is None
    assert isinstance(look_up_deferred(storage, "recipe-3"), JobHandle)


def test_list_pending_deferred_skips_malformed_records_rather_than_aborting():
    storage = MemStorage()
    _write_raw(storage, "bad-1", {"status": "pending", "policy": "not-a-mapping"})
    write_deferred(
        storage,
        "good-1",
        JobHandle(
            task="tag",
            recipe_hash="good-1",
            backend="litellm",
            ref="deferred:good-1",
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "hi"},), policy=LLMRequestPolicy()
            ),
        ),
        now=NOW,
    )

    pending = list_pending_deferred(storage)
    assert {handle.recipe_hash for handle in pending} == {"good-1"}


def test_list_pending_deferred_rejects_a_corrupt_attempted_requests_value():
    """A non-negative int (or absent, for a record predating this field) is the only shape
    `attempted_requests` may take -- a string, bool, or negative value must isolate the whole
    record as corrupt rather than reach ledger settlement math (CodeRabbit, PR #1007)."""
    storage = MemStorage()
    for recipe_hash, bad_value in (
        ("bad-string", "two"),
        ("bad-bool", True),
        ("bad-negative", -1),
    ):
        _write_raw(
            storage,
            recipe_hash,
            {
                "status": "pending",
                "task": "tag",
                "recipe_hash": recipe_hash,
                "backend": "litellm",
                "ref": f"deferred:{recipe_hash}",
                "attempted_requests": bad_value,
            },
        )
    write_deferred(
        storage,
        "good-1",
        JobHandle(
            task="tag",
            recipe_hash="good-1",
            backend="litellm",
            ref="deferred:good-1",
            attempted_requests=0,
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "hi"},), policy=LLMRequestPolicy()
            ),
        ),
        now=NOW,
    )

    pending = {handle.recipe_hash: handle for handle in list_pending_deferred(storage)}
    # 0 is a legitimate (falsy but valid) attempted_requests value -- e.g. a request rejected as
    # already-over-quota on its very first attempt -- and must round-trip, not be treated as absent.
    assert set(pending) == {"good-1"}
    assert pending["good-1"].attempted_requests == 0


def _write_raw(storage: MemStorage, recipe_hash: str, record: dict) -> None:
    import json
    import tempfile
    from pathlib import Path

    from citypods.compute.llm_deferred import deferred_key

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "record.json"
        path.write_text(json.dumps(record))
        storage.put_file(deferred_key(recipe_hash), path, "application/json")


def test_a_deferred_capsule_keeps_the_jobs_output_budget_and_timeout():
    # Without these a rebuilt job fell back to the 1,024-token margin and the direct-call default
    # timeout, silently dropping the job's own budget and deadline.
    handle = JobHandle(
        task="tag",
        recipe_hash="r-capsule",
        backend="litellm",
        ref="deferred",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},),
            policy=LLMRequestPolicy(),
            output_token_budget=16_384,
            timeout=45.0,
            max_tokens_mode="route_max",
        ),
    )
    decoded = llm_deferred._decode_record(llm_deferred._record_for(handle))
    assert decoded.deferred_request.output_token_budget == 16_384
    assert decoded.deferred_request.timeout == 45.0
    # A rebuilt route_max job must still send the route's limit, not truncate at its reservation.
    assert decoded.deferred_request.max_tokens_mode == "route_max"


def test_a_capsule_written_before_those_fields_existed_keeps_the_old_defaults():
    record = llm_deferred._record_for(
        JobHandle(
            task="tag",
            recipe_hash="r-old",
            backend="litellm",
            ref="deferred",
            deferred_request=DeferredLLMRequest(
                messages=({"role": "user", "content": "hi"},), policy=LLMRequestPolicy()
            ),
        )
    )
    record.pop("output_token_budget")
    decoded = llm_deferred._decode_record(record)
    assert (
        decoded.deferred_request.output_token_budget
        == DeferredLLMRequest(messages=(), policy=LLMRequestPolicy()).output_token_budget
    )
    assert decoded.deferred_request.timeout is None
    assert decoded.deferred_request.max_tokens_mode is None


def test_terminal_failure_from_old_handle_cannot_delete_new_snapshot_record():
    storage = MemStorage()
    old = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="old")
    newer = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="new")
    write_deferred(storage, "r1", newer, now=NOW)
    snapshot = load_deferred_snapshot(storage)
    assert discard_terminal_failure(storage, snapshot, old, RuntimeError("failed"), now=NOW) == 0
    assert look_up_deferred(storage, "r1") == newer
    assert not storage.exists(deferred_failure_key("r1"))
    assert list(snapshot.pending()) == [newer]


@pytest.mark.parametrize("reason", ["route_retired", "unadmissible"])
def test_structural_audit_preserves_retry_and_schema_state_and_blocks_unchanged_generation(
    reason, tmp_path, monkeypatch
):
    import hashlib
    import json

    from citypods.compute.llm import LLMDispatchTerminalError
    from citypods.compute.llm_submission_telemetry import TELEMETRY_FILE_ENV

    destination = tmp_path / "recovery.jsonl"
    monkeypatch.setenv(TELEMETRY_FILE_ENV, str(destination))

    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="r-structural", backend="llm-dispatch-v2", ref="j1")
    context = {"route_generations": {"old": "old-gen"}, "input_identity": "input-sha"}
    write_deferred(storage, handle.recipe_hash, handle, now=NOW, recovery_context=context)
    _write_json(
        storage,
        deferred_failure_key(handle.recipe_hash),
        b'{"failure_count": 2, "schema_correction_attempted": true}',
    )
    snapshot = load_deferred_snapshot(storage, now=NOW)
    error = LLMDispatchTerminalError(
        "unusable", terminal_reason=reason, terminal_catalog_digest="catalog-sha"
    )
    assert discard_terminal_failure(storage, snapshot, handle, error, structural=True, now=NOW) == 2
    audit = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    assert audit["failure_count"] == 2
    assert audit["schema_correction_attempted"]
    assert audit["terminal_catalog_digest"] == "catalog-sha"
    assert audit["input_identity"] == "input-sha"
    assert audit["original_ref"] == "j1"
    assert look_up_deferred(storage, handle.recipe_hash) is None
    assert not terminal_failure_retry_allowed(storage, handle.recipe_hash, recovery_context=context)
    assert not terminal_failure_retry_allowed(storage, handle.recipe_hash)
    new = {"route_generations": {"new": "new-gen"}}
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash, recovery_context=new)
    assert not terminal_failure_retry_allowed(
        storage, handle.recipe_hash, recovery_context={"route_generations": {}}
    )
    events = [json.loads(line) for line in destination.read_text().splitlines()]
    assert len(events) == 5
    assert all(
        event["recipe_fingerprint"] == hashlib.sha256(handle.recipe_hash.encode()).hexdigest()
        for event in events
    )
    assert all(event["terminal_reason"] == reason for event in events)
    assert all(event["catalog_digest"] == "catalog-sha" for event in events)
    assert events[0]["operation"] == "audit_persisted"
    assert events[0]["failure_count_before"] == events[0]["failure_count_after"] == 2
    assert events[0]["schema_correction_before"] is events[0]["schema_correction_after"] is True
    assert [event["allowed"] for event in events[1:]] == [False, False, True, False]
    assert events[2]["disposition"] == "missing_recovery_context"
    assert events[3]["disposition"] == "new_fitting_generation"
    for sensitive in (
        "input-sha",
        "r-structural",
        "original_ref",
        "route_generations",
        "last_error",
    ):
        assert sensitive not in destination.read_text()


def test_structural_audit_failure_leaves_handle_and_snapshot_recoverable(monkeypatch, tmp_path):
    from citypods.compute.llm import LLMDispatchTerminalError
    from citypods.compute.llm_submission_telemetry import TELEMETRY_FILE_ENV

    destination = tmp_path / "recovery.jsonl"
    monkeypatch.setenv(TELEMETRY_FILE_ENV, str(destination))

    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")
    write_deferred(storage, "r1", handle, now=NOW)
    snapshot = load_deferred_snapshot(storage, now=NOW)
    original = llm_deferred._write_json

    def fail_marker(storage, key, body):
        if key == deferred_failure_key("r1"):
            raise OSError("audit unavailable")
        return original(storage, key, body)

    monkeypatch.setattr(llm_deferred, "_write_json", fail_marker)
    error = LLMDispatchTerminalError(
        "unusable", terminal_reason="route_retired", terminal_catalog_digest="catalog"
    )
    with pytest.raises(OSError, match="audit unavailable"):
        discard_terminal_failure(storage, snapshot, handle, error, structural=True, now=NOW)
    assert look_up_deferred(storage, "r1") == handle
    assert list(snapshot.pending()) == [handle]
    assert not destination.exists()


def test_recovery_telemetry_io_failure_cannot_change_audit_or_admission(tmp_path, monkeypatch):
    from citypods.compute.llm import LLMDispatchTerminalError
    from citypods.compute.llm_submission_telemetry import TELEMETRY_FILE_ENV

    monkeypatch.setenv(TELEMETRY_FILE_ENV, str(tmp_path))  # A directory cannot accept JSONL writes.
    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")
    write_deferred(storage, "r1", handle, now=NOW)
    snapshot = load_deferred_snapshot(storage, now=NOW)
    error = LLMDispatchTerminalError(
        "unusable", terminal_reason="route_retired", terminal_catalog_digest="catalog"
    )
    assert discard_terminal_failure(storage, snapshot, handle, error, structural=True, now=NOW) == 0
    assert _read_json(storage, deferred_failure_key("r1"))["status"] == "structural_blocked"
    assert look_up_deferred(storage, "r1") is None
    assert not terminal_failure_retry_allowed(storage, "r1")


def test_structural_submission_fence_outlives_audit_ttl_until_recipe_completes():
    from citypods.compute.llm import LLMDispatchTerminalError

    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")
    write_deferred(storage, "r1", handle, now=NOW)
    error = LLMDispatchTerminalError(
        "oversized", terminal_reason="unadmissible", terminal_catalog_digest="catalog"
    )
    discard_terminal_failure(
        storage,
        snapshot_deferred_handles(storage, [handle]),
        handle,
        error,
        structural=True,
        now=NOW,
    )
    later = NOW + timedelta(days=DEFAULT_FAILURE_MARKER_TTL_DAYS + 1)
    assert llm_deferred.prune_expired_failure_markers(storage, now=later) == 0
    assert storage.exists(deferred_failure_key("r1"))
    write_deferred(storage, "r1", JobResult(task="tag", recipe_hash="r1", output={}), now=later)
    assert llm_deferred.prune_expired_failure_markers(storage, now=later) == 1


def test_tag_quota_exhaustion_preserves_retry_budget_and_fences_recipe():
    from citypods.compute.llm import LLMDispatchTerminalError

    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="quota", backend="llm-dispatch-v2", ref="j1")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    error = LLMDispatchTerminalError("quota", terminal_reason="tag_quota_recovery_exhausted")
    assert not error.structural
    assert (
        discard_terminal_failure(
            storage, snapshot_deferred_handles(storage, [handle]), handle, error, now=NOW
        )
        == 0
    )
    marker = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    assert marker["status"] == "quota_blocked"
    assert marker["failure_count"] == 0
    assert not terminal_failure_retry_allowed(storage, handle.recipe_hash)
    later = NOW + timedelta(days=DEFAULT_FAILURE_MARKER_TTL_DAYS + 1)
    assert llm_deferred.prune_expired_failure_markers(storage, now=later) == 0


def test_pending_audit_rotates_without_route_or_terminal_feed_dependency():
    storage = MemStorage()
    handles = [
        JobHandle(
            task="agenda-item-extract",
            recipe_hash=f"recipe-{i}",
            ref=f"job-{i}",
            backend="llm-dispatch-v2",
            model="gemini/gemini-3.1-flash-lite",
        )
        for i in range(3)
    ]
    for handle in handles:
        write_deferred(storage, handle.recipe_hash, handle)
        # Simulate a lost terminal-feed reverse pointer. The independent model pointer survives.
        storage.delete(f"{DEFERRED_INDEX_V2_REF_PREFIX}{handle.ref}.json")
    first, cursor = llm_deferred.load_pending_audit_snapshot(storage, limit=2)
    assert {h.ref for h in first.pending()} == {"job-0", "job-1"}
    llm_deferred.write_pending_audit_cursor(storage, cursor)
    second, cursor = llm_deferred.load_pending_audit_snapshot(storage, limit=2)
    assert [h.ref for h in second.pending()] == ["job-2"]
    assert cursor == ""
    llm_deferred.write_pending_audit_cursor(storage, cursor)
    wrapped, _ = llm_deferred.load_pending_audit_snapshot(storage, limit=2)
    assert {h.ref for h in wrapped.pending()} == {"job-0", "job-1"}


def test_weekly_pointer_refresh_reaches_handles_with_no_remaining_index():
    storage = MemStorage()
    handle = JobHandle(
        task="tag",
        recipe_hash="unindexed",
        ref="lost",
        backend="llm-dispatch-v2",
        model="gemini/gemini-3.1-flash-lite",
    )
    write_deferred(storage, handle.recipe_hash, handle)
    snapshot = load_deferred_snapshot(storage, include_ineligible=True)
    for key, _ in list(storage.list_objects(llm_deferred.DEFERRED_INDEX_PREFIX)):
        storage.delete(key)
    assert not list(storage.list_objects(llm_deferred.DEFERRED_INDEX_PREFIX))
    assert llm_deferred.refresh_pending_pointers(storage, snapshot) == 1
    assert look_up_v2_deferred_ref(storage, handle.ref) == handle
    audit, _ = llm_deferred.load_pending_audit_snapshot(storage)
    assert list(audit.pending()) == [handle]


@pytest.mark.parametrize(
    "task,expected",
    [
        ("moment-extraction", "moment-extraction"),
        ("tag", None),
    ],
)
def test_legacy_pending_moments_restore_the_known_contract(task, expected):
    storage = MemStorage()
    handle = JobHandle(task=task, recipe_hash="legacy", backend="llm-dispatch-v2", ref="old")
    write_deferred(storage, "legacy", handle)
    assert look_up_deferred(storage, "legacy").structured_output == expected


def test_invalid_completed_results_exhaust_existing_retry_budget():
    storage = MemStorage()
    result = JobResult(task="moment-extraction", recipe_hash="bad", output={"wrong": []})
    for attempt in range(llm_deferred.MAX_TERMINAL_FAILURE_RETRIES):
        write_deferred(storage, "bad", result, now=NOW + timedelta(seconds=attempt))
        assert discard_completed_result(storage, "bad", result, error=ValueError("private text"))
        marker = _read_json(storage, deferred_failure_key("bad"))
        assert marker["failure_count"] == attempt + 1
        assert "private text" not in marker["last_error"]
    assert not terminal_failure_retry_allowed(storage, "bad")


def test_invalid_completed_result_failed_delete_is_not_counted_twice(monkeypatch):
    storage = MemStorage()
    result = JobResult(task="moment-extraction", recipe_hash="bad", output={"wrong": []})
    write_deferred(storage, "bad", result)
    original_delete = storage.delete
    monkeypatch.setattr(storage, "delete", lambda key: (_ for _ in ()).throw(OSError("offline")))
    with pytest.raises(OSError):
        discard_completed_result(storage, "bad", result, error=ValueError())
    monkeypatch.setattr(storage, "delete", original_delete)
    assert discard_completed_result(storage, "bad", result, error=ValueError())
    assert _read_json(storage, deferred_failure_key("bad"))["failure_count"] == 1


def test_invalid_completed_result_keeps_cache_if_audit_write_fails(monkeypatch):
    storage = MemStorage()
    result = JobResult(task="moment-extraction", recipe_hash="bad", output={"wrong": []})
    write_deferred(storage, "bad", result)
    monkeypatch.setattr(
        storage, "put_file", lambda *args: (_ for _ in ()).throw(OSError("offline"))
    )
    with pytest.raises(OSError):
        discard_completed_result(storage, "bad", result, error=ValueError())
    assert look_up_deferred(storage, "bad") == result


def test_deferred_round_trip_preserves_every_policy_field_and_request_metadata():
    policy = LLMRequestPolicy(
        allowed_models=("gemini/gemini-3.5-flash-lite",),
        allow_paid=True,
        allow_experimental=True,
        deadline_at=NOW,
        purpose="r6-moments",
        require_direct=True,
        submit_next=True,
        allow_batch=False,
        allow_dispatch_overflow=True,
        queue_only=True,
        timeout_class="fast",
        priority=0,
        backup_models=("zai/glm-5.3-flash",),
        backup_after_attempts=2,
        allowed_route_ids=("pinned-route",),
    )
    handle = JobHandle(
        task="moment-extraction",
        recipe_hash="all-fields",
        backend="llm-dispatch-v2",
        ref="deferred:test",
        structured_output="moment-extraction",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "test"},),
            policy=policy,
            timeout=720,
            max_tokens_mode="route_max",
            output_token_budget=36864,
        ),
    )
    storage = MemStorage()
    write_deferred(storage, handle.recipe_hash, handle)
    assert look_up_deferred(storage, handle.recipe_hash) == handle
    assert not llm_deferred.needs_moments_replan(look_up_deferred(storage, handle.recipe_hash))


def test_legacy_moments_replan_never_deletes_a_newer_submission_or_completion():
    from dataclasses import replace

    storage = MemStorage()
    legacy = JobHandle(
        task="moment-extraction",
        recipe_hash="legacy",
        backend="llm-dispatch-v2",
        ref="deferred:old",
        structured_output="moment-extraction",
        deferred_request=DeferredLLMRequest(
            messages=(), policy=LLMRequestPolicy(), metadata_version=0
        ),
    )
    write_deferred(storage, legacy.recipe_hash, legacy)
    submitted = replace(legacy, ref="accepted-job", deferred_request=None)
    write_deferred(storage, legacy.recipe_hash, submitted)
    assert not llm_deferred.discard_legacy_moments_request(storage, legacy)
    assert look_up_deferred(storage, legacy.recipe_hash) == submitted
    completed = JobResult(task=legacy.task, recipe_hash=legacy.recipe_hash, output={})
    write_deferred(storage, legacy.recipe_hash, completed)
    assert not llm_deferred.discard_legacy_moments_request(storage, legacy)
    assert look_up_deferred(storage, legacy.recipe_hash) == completed


@pytest.mark.parametrize("routes", [None, ()])
def test_deferred_route_pin_none_and_empty_are_distinct(routes):
    storage = MemStorage()
    handle = _pending_handle("pins")
    from dataclasses import replace

    handle = replace(
        handle,
        deferred_request=replace(
            handle.deferred_request,
            policy=replace(handle.deferred_request.policy, allowed_route_ids=routes),
        ),
    )
    write_deferred(storage, "pins", handle)
    assert look_up_deferred(storage, "pins").deferred_request.policy.allowed_route_ids == routes


def test_missing_capsule_version_stays_legacy_across_rewrites():
    import json
    from dataclasses import replace

    storage = MemStorage()
    handle = replace(
        _pending_handle("legacy-format"),
        task="moment-extraction",
        structured_output="moment-extraction",
    )
    write_deferred(storage, handle.recipe_hash, handle)
    raw = _read_json(storage, deferred_key(handle.recipe_hash))
    raw.pop("request_metadata_version")
    _write_json(storage, deferred_key(handle.recipe_hash), json.dumps(raw).encode())
    legacy = look_up_deferred(storage, handle.recipe_hash)
    assert legacy.deferred_request.metadata_version == 0
    assert llm_deferred.needs_moments_replan(legacy)
    write_deferred(storage, handle.recipe_hash, legacy)
    assert look_up_deferred(storage, handle.recipe_hash).deferred_request.metadata_version == 0


def test_repeated_terminal_observation_of_same_worker_job_counts_once():
    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="same-failure", backend="llm-dispatch-v2", ref="j1")
    for _ in range(3):
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
        snapshot = snapshot_deferred_handles(storage, [handle])
        assert (
            discard_terminal_failure(storage, snapshot, handle, RuntimeError("failed"), now=NOW)
            == 1
        )
    marker = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    assert marker["status"] == "retryable"
    assert marker["last_failed_ref"] == "j1"


def test_out_of_order_terminal_replay_does_not_count_a_failed_job_twice():
    storage = MemStorage()
    for ref, expected in (("j1", 1), ("j2", 2), ("j1", 2)):
        handle = JobHandle(
            task="tag", recipe_hash="out-of-order", backend="llm-dispatch-v2", ref=ref
        )
        write_deferred(storage, handle.recipe_hash, handle, now=NOW)
        snapshot = snapshot_deferred_handles(storage, [handle])
        assert (
            discard_terminal_failure(storage, snapshot, handle, RuntimeError("failed"), now=NOW)
            == expected
        )
    marker = _read_json(storage, deferred_failure_key("out-of-order"))
    assert marker["failed_refs"] == ["j1", "j2"]


def test_terminal_failure_marker_preserves_safe_worker_failure_class():
    from citypods.compute.llm import LLMDispatchTerminalError

    storage = MemStorage()
    handle = JobHandle(task="tag", recipe_hash="failure-class", backend="llm-dispatch-v2", ref="j1")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    snapshot = snapshot_deferred_handles(storage, [handle])
    error = LLMDispatchTerminalError(
        "failed",
        terminal_reason="provider_server_error",
        diagnostic={
            "status": 503,
            "outcome": "terminal_error",
            "route_id": "route-1",
            "model": "gemini/model",
            "untrusted_body": "sensitive content",
        },
    )
    discard_terminal_failure(storage, snapshot, handle, error, now=NOW)
    marker = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    assert marker["failure_class"] == "server_error"
    assert marker["diagnostic"] == {
        "status": 503,
        "outcome": "terminal_error",
        "route_id": "route-1",
        "model": "gemini/model",
    }
    assert error.structural is False


def test_schema_correction_preserves_manual_retry_generation():
    storage = MemStorage()
    handle = _pending_handle("reset-schema")
    generation = "a" * 32
    marker = {"status": "retryable", "failure_count": 0, "retry_generation": generation}
    _write_json(storage, deferred_failure_key(handle.recipe_hash), json.dumps(marker).encode())
    record_schema_correction(storage, handle, RuntimeError("schema failure"), now=NOW)
    saved = _read_json(storage, deferred_failure_key(handle.recipe_hash))
    assert saved["retry_generation"] == generation


def test_a_split_required_packet_is_refused_unchanged_only_while_it_can_shrink():
    from citypods.compute.llm import LLMDispatchTerminalError
    from citypods.compute.llm_deferred import needs_split

    storage = MemStorage()
    handle = _pending_handle("recipe-split")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    snapshot = load_deferred_snapshot(storage, now=NOW)
    assert needs_split(storage, handle.recipe_hash) is False

    error = LLMDispatchTerminalError(
        "failed", terminal_reason="split_required", diagnostic={"status": 200}
    )
    discard_terminal_failure(storage, snapshot, handle, error, now=NOW)

    assert needs_split(storage, handle.recipe_hash) is True
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash, splittable=True) is False
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash) is True


def test_a_content_block_splits_a_packet_that_can_shrink():
    from citypods.compute.llm import LLMDispatchTerminalError
    from citypods.compute.llm_deferred import content_refused, needs_split

    storage = MemStorage()
    handle = _pending_handle("recipe-blocked")
    write_deferred(storage, handle.recipe_hash, handle, now=NOW)
    snapshot = load_deferred_snapshot(storage, now=NOW)

    error = LLMDispatchTerminalError(
        "failed", terminal_reason="content_policy_violation", diagnostic={"status": 400}
    )
    discard_terminal_failure(storage, snapshot, handle, error, now=NOW)

    assert needs_split(storage, handle.recipe_hash) is True
    assert content_refused(storage, handle.recipe_hash) is True
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash, splittable=True) is False
    # A single-item packet keeps the ordinary retry budget.
    assert terminal_failure_retry_allowed(storage, handle.recipe_hash) is True
