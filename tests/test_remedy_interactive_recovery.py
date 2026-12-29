"""Recovery state for timed-out interactive unexpected-body classifications."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm_deferred import write_deferred
from citypods.remedy_interactive_recovery import (
    delete_recovery_request,
    load_recovery_requests,
    prune_expired_recovery_requests,
    ready_recovery_requests,
    recovery_key,
    save_recovery_request,
)
from tests._cas_fake import MemStorage


def _evidence():
    return {
        "source_key": "test-source",
        "city": {"slug": "test-city"},
        "existing_feeds": [{"slug": "test-city-council"}],
        "unexpected_findings": [
            {
                "unexpected_body": "Planning Board",
                "count": 1,
                "episodes": [],
            }
        ],
    }


def test_recovery_request_waits_for_a_completed_result_and_prunes_after_ttl():
    from citypods.audit_remedy import evidence_recipe_hash

    storage = MemStorage()
    evidence = _evidence()
    base = evidence_recipe_hash(evidence)
    key = save_recovery_request(
        storage, evidence=evidence, issue="123", apply=True, digest="abc123"
    )
    assert key == recovery_key(base, issue="123", apply=True)
    records = load_recovery_requests(storage)
    assert records == [
        {
            "schema_version": 1,
            "base_recipe_hash": base,
            "evidence": evidence,
            "issue": "123",
            "apply": True,
            "digest": "abc123",
            "created_at": records[0]["created_at"],
            "key": key,
        }
    ]
    assert ready_recovery_requests(storage) == []

    pending = JobHandle(
        task="tag",
        recipe_hash=f"{base}-repair-0",
        backend="llm-dispatch-v2",
        ref="job-pending",
    )
    write_deferred(storage, pending.recipe_hash, pending)
    assert ready_recovery_requests(storage) == []

    completed = JobResult(
        task="tag",
        recipe_hash=f"{base}-repair-0",
        output={"choices": []},
        model="test-model",
    )
    write_deferred(storage, completed.recipe_hash, completed)
    ready = ready_recovery_requests(storage)
    assert [record["base_recipe_hash"] for record in ready] == [base]

    future = datetime.now(UTC) + timedelta(days=15)
    assert prune_expired_recovery_requests(storage, records, now=future) == 1
    assert load_recovery_requests(storage) == []
    assert delete_recovery_request(storage, key=key) is True


def test_classify_timeout_keeps_recovery_request_and_success_keeps_it_for_cleanup(monkeypatch):
    from citypods import audit_remedy
    from citypods.compute.interactive import InteractiveTimeout

    storage = MemStorage()
    evidence = _evidence()
    context = {"issue": "123", "apply": True, "digest": "abc123"}

    def timeout(*_args, **_kwargs):
        raise InteractiveTimeout("still queued")

    monkeypatch.setattr(audit_remedy, "submit_and_wait", timeout)
    with pytest.raises(InteractiveTimeout):
        audit_remedy.classify_unexpected_bodies(
            evidence,
            storage=storage,
            backend=object(),
            recovery_context=context,
        )
    assert len(load_recovery_requests(storage)) == 1

    base = audit_remedy.evidence_recipe_hash(evidence)
    output = {
        "proposals": [
            {
                "finding_id": "f0",
                "action": "manual_review",
                "rationale": "Needs a maintainer decision.",
            }
        ]
    }
    result = JobResult(
        task="tag",
        recipe_hash=f"{base}-repair-0",
        model="test-model",
        output={"choices": [{"message": {"content": json.dumps(output)}}]},
    )
    monkeypatch.setattr(audit_remedy, "submit_and_wait", lambda *_a, **_k: result)
    remedy = audit_remedy.classify_unexpected_bodies(
        evidence,
        storage=storage,
        backend=object(),
        recovery_context=context,
    )
    assert remedy.model == "test-model"
    assert len(load_recovery_requests(storage)) == 1
    assert delete_recovery_request(storage, evidence=evidence, issue="123", apply=True) is True
    assert load_recovery_requests(storage) == []


def test_batch_evidence_flag_is_accepted():
    import importlib.util
    import sys
    from pathlib import Path

    script = Path(__file__).parent.parent / "scripts" / "remedy_unexpected_bodies.py"
    spec = importlib.util.spec_from_file_location("remedy_unexpected_bodies_recovery", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    args = module.parse_args(["--evidence-file", "evidence.json", "--batch-evidence"])
    assert args.batch_evidence is True


def test_recovery_script_checks_ready_request_and_runs_it_once(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    storage = MemStorage()
    evidence = _evidence()
    from citypods.audit_remedy import evidence_recipe_hash

    base = evidence_recipe_hash(evidence)
    save_recovery_request(storage, evidence=evidence, issue="123", apply=True, digest="abc123")
    script = Path(__file__).parent.parent / "scripts" / "remedy_interactive_recovery.py"
    spec = importlib.util.spec_from_file_location("remedy_interactive_recovery_script", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_storage", lambda _repo_root: storage)

    summary_path = tmp_path / "check.json"
    assert (
        module.main(["--check", "--repo-root", str(tmp_path), "--output", str(summary_path)]) == 0
    )
    assert json.loads(summary_path.read_text()) == {
        "recovery_records": 1,
        "ready": 0,
        "keys": [],
    }

    write_deferred(
        storage,
        f"{base}-repair-0",
        JobResult(
            task="tag",
            recipe_hash=f"{base}-repair-0",
            output={"choices": []},
            model="test-model",
        ),
    )
    assert (
        module.main(["--check", "--repo-root", str(tmp_path), "--output", str(summary_path)]) == 0
    )
    assert json.loads(summary_path.read_text())["ready"] == 1

    observed = []

    def fake_run(command, **kwargs):
        evidence_path = Path(command[command.index("--evidence-file") + 1])
        observed.append((command, kwargs, json.loads(evidence_path.read_text())))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    assert module.main(["--run", "--repo-root", str(tmp_path)]) == 0
    assert len(observed) == 1
    command, kwargs, payload = observed[0]
    assert "--batch-evidence" in command and "--apply" in command
    assert command[command.index("--issue") + 1] == "123"
    assert payload == {"sources": [evidence], "digest": "abc123"}
    assert kwargs["cwd"] == tmp_path.resolve()
    assert load_recovery_requests(storage) == []


def test_same_evidence_with_different_context_keeps_both_requests():
    storage = MemStorage()
    evidence = _evidence()
    first = save_recovery_request(storage, evidence=evidence, issue="123", apply=True)
    second = save_recovery_request(storage, evidence=evidence, issue="123", apply=False)
    third = save_recovery_request(storage, evidence=evidence, issue="456", apply=True)
    assert len({first, second, third}) == 3
    records = load_recovery_requests(storage)
    assert sorted(record["key"] for record in records) == sorted([first, second, third])
    assert delete_recovery_request(storage, key=first) is True
    assert {record["key"] for record in load_recovery_requests(storage)} == {second, third}


def test_recovery_load_skips_an_unavailable_object():
    from citypods.storage.base import StorageReadUnavailable

    class Flaky(MemStorage):
        fail_key = ""

        def get_file(self, key, local_path):
            if key == self.fail_key:
                raise StorageReadUnavailable(key, TimeoutError("slow"))
            return super().get_file(key, local_path)

    storage = Flaky()
    evidence = _evidence()
    first = save_recovery_request(storage, evidence=evidence, issue="123", apply=True)
    second = save_recovery_request(storage, evidence=evidence, issue="456", apply=True)
    storage.fail_key = first
    records = load_recovery_requests(storage)
    assert [record["key"] for record in records] == [second]


def test_failed_recovery_attempt_rotates_to_the_next_ready_request(tmp_path, monkeypatch):
    import importlib.util
    import sys
    from pathlib import Path
    from types import SimpleNamespace

    from citypods.audit_remedy import evidence_recipe_hash

    storage = MemStorage()
    evidence = _evidence()
    base = evidence_recipe_hash(evidence)
    first = save_recovery_request(storage, evidence=evidence, issue="123", apply=True)
    second = save_recovery_request(storage, evidence=evidence, issue="456", apply=True)
    write_deferred(
        storage,
        f"{base}-repair-0",
        JobResult(
            task="tag",
            recipe_hash=f"{base}-repair-0",
            output={"choices": []},
            model="test-model",
        ),
    )
    script = Path(__file__).parent.parent / "scripts" / "remedy_interactive_recovery.py"
    spec = importlib.util.spec_from_file_location("remedy_interactive_recovery_rotation", script)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_storage", lambda _repo_root: storage)
    attempts = []

    def fake_run(command, **kwargs):
        attempts.append(command[command.index("--issue") + 1])
        return SimpleNamespace(returncode=1 if len(attempts) == 1 else 0)

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    assert module.main(["--run", "--repo-root", str(tmp_path)]) == 1
    records = load_recovery_requests(storage)
    assert len(records) == 2
    assert {record["key"] for record in records} == {first, second}
    assert any(record.get("last_attempt_at") for record in records if record["key"] == first)
    assert module.main(["--run", "--repo-root", str(tmp_path)]) == 0
    assert attempts == ["123", "456"]
    assert [record["key"] for record in load_recovery_requests(storage)] == [first]


def test_truncated_classification_retires_the_recovery_request(monkeypatch):
    from citypods import audit_remedy
    from citypods.audit_remedy import evidence_recipe_hash

    storage = MemStorage()
    evidence = _evidence()
    base = evidence_recipe_hash(evidence)
    context = {"issue": "123", "apply": True, "digest": "abc123"}
    result = JobResult(
        task="tag",
        recipe_hash=f"{base}-repair-0",
        model="test-model",
        output={
            "choices": [
                {"finish_reason": "length", "message": {"content": "{"}},
            ]
        },
    )
    monkeypatch.setattr(audit_remedy, "submit_and_wait", lambda *_a, **_k: result)
    with pytest.raises(audit_remedy.RemedyContextLimitError):
        audit_remedy.classify_unexpected_bodies(
            evidence,
            storage=storage,
            backend=object(),
            recovery_context=context,
        )
    assert load_recovery_requests(storage) == []
