from contextlib import contextmanager

import pytest

import citypods.compute.llm_deferred as llm_deferred
from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_deferred import (
    DEFERRED_INDEX_PENDING_PREFIX,
    look_up_deferred,
    purge_unsubmitted_deferred,
    write_deferred,
)
from citypods.compute.llm_policy import DeferredLLMRequest, LLMRequestPolicy
from scripts import llm_deferred_sweep
from tests._cas_fake import MemStorage


def _refused(recipe_hash: str, *, purpose: str = "chapter-titles") -> JobHandle:
    """A queue-refused job: synthetic ref, policy capsule, nothing at the Worker."""
    return JobHandle(
        task="chapter-titles",
        recipe_hash=recipe_hash,
        backend="llm-dispatch-v2",
        ref=f"deferred-purpose_queue_full-{recipe_hash}",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},),
            policy=LLMRequestPolicy(purpose=purpose, queue_only=True),
        ),
    )


def _submitted(recipe_hash: str, *, purpose: str = "chapter-titles") -> JobHandle:
    """An accepted queue-only job: the Worker owns this id and must keep its record."""
    return JobHandle(
        task="chapter-titles",
        recipe_hash=recipe_hash,
        backend="llm-dispatch-v2",
        ref=f"job-{recipe_hash}",
        deferred_request=DeferredLLMRequest(
            messages=({"role": "user", "content": "hi"},),
            policy=LLMRequestPolicy(purpose=purpose, queue_only=True),
        ),
    )


def test_purge_dry_run_counts_without_deleting():
    storage = MemStorage()
    write_deferred(storage, "refused-1", _refused("refused-1"))

    summary = purge_unsubmitted_deferred(storage, "chapter-titles", dry_run=True)

    assert summary["matched"] == 1
    assert summary["deleted"] == 0
    assert look_up_deferred(storage, "refused-1") is not None


def test_purge_deletes_only_never_submitted_records_of_that_purpose():
    storage = MemStorage()
    write_deferred(storage, "refused-1", _refused("refused-1"))
    write_deferred(storage, "submitted-1", _submitted("submitted-1"))
    write_deferred(storage, "other-purpose", _refused("other-purpose", purpose="chapter-agenda"))

    summary = purge_unsubmitted_deferred(storage, "chapter-titles", dry_run=False)

    assert summary["matched"] == 1
    assert summary["deleted"] == 1
    assert summary["submitted_left"] == 1
    assert summary["rewritten_left"] == 0
    assert summary["unavailable"] == 0
    assert look_up_deferred(storage, "refused-1") is None
    # A Worker-owned job keeps its record, or its result lands on a recipe nothing reads.
    assert look_up_deferred(storage, "submitted-1") is not None
    assert look_up_deferred(storage, "other-purpose") is not None


def test_purge_removes_the_pending_index_pointers_it_deletes():
    storage = MemStorage()
    write_deferred(storage, "refused-1", _refused("refused-1"))
    assert list(storage.list_objects(DEFERRED_INDEX_PENDING_PREFIX))

    purge_unsubmitted_deferred(storage, "chapter-titles", dry_run=False)

    assert not [
        key for key, _ in storage.list_objects(DEFERRED_INDEX_PENDING_PREFIX) if "refused-1" in key
    ]


def test_purge_ignores_completed_records():
    storage = MemStorage()
    write_deferred(
        storage,
        "done-1",
        JobResult(task="chapter-titles", recipe_hash="done-1", output={}, model="m"),
    )

    summary = purge_unsubmitted_deferred(storage, "chapter-titles", dry_run=False)

    assert summary["matched"] == 0
    assert look_up_deferred(storage, "done-1") is not None


def test_purge_lists_the_whole_registry_not_only_routes_with_capacity(monkeypatch):
    """The indexed listing hides exhausted/paused route partitions, where a purge's targets live."""
    captured = {}
    real = llm_deferred.load_deferred_snapshot

    def spy(storage, **kwargs):
        captured.update(kwargs)
        return real(storage, **kwargs)

    monkeypatch.setattr(llm_deferred, "load_deferred_snapshot", spy)
    purge_unsubmitted_deferred(MemStorage(), "chapter-titles", dry_run=True)

    assert captured.get("include_ineligible") is True


def test_purge_holds_the_canonical_record_lease_while_deleting(monkeypatch):
    """A producer's newer write must not be dropped; canonical writes take this lease."""
    storage = MemStorage()
    write_deferred(storage, "refused-1", _refused("refused-1"))
    held = []
    real = llm_deferred._deferred_record_lock

    @contextmanager
    def spy(storage_, recipe_hash):
        held.append(recipe_hash)
        with real(storage_, recipe_hash):
            yield

    monkeypatch.setattr(llm_deferred, "_deferred_record_lock", spy)
    summary = purge_unsubmitted_deferred(storage, "chapter-titles", dry_run=False)

    assert (summary["matched"], summary["deleted"]) == (1, 1)
    assert held == ["refused-1"]


def test_purge_apply_requires_a_purpose():
    with pytest.raises(SystemExit):
        llm_deferred_sweep.main(["--purge-apply"])


def test_purge_cannot_be_combined_with_the_other_maintenance_modes():
    with pytest.raises(SystemExit):
        llm_deferred_sweep.main(["--purge-purpose", "chapter-titles", "--full-prune-only"])
    with pytest.raises(SystemExit):
        llm_deferred_sweep.main(["--purge-purpose", "chapter-titles", "--repair-index"])
