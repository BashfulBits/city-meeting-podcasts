"""Tests for bounded bundled LLM dispatch v2 Python client."""

import copy
import json
import json as _json_module  # alias for use inside mocks whose own `json=` kwarg shadows the name
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests
from pydantic import BaseModel, ConfigDict

from citypods.compute.base import InferenceJob, JobHandle, JobResult
from citypods.compute.llm import (
    BatchDispatchOutcome,
    BatchingDispatchBackend,
    LiteLLMBackend,
    LLMBackendConfig,
    LLMBackendError,
    LLMDispatchRejectedError,
    LLMDispatchTerminalError,
    LLMStructuredOutputError,
    LLMUpstreamPassthroughError,
    dispatch_job_batch,
)
from citypods.compute.llm_deferred import write_deferred
from citypods.compute.llm_policy import LLMRequestPolicy
from citypods.compute.structured import register_response_model


class _PongOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pong: bool


register_response_model("dispatch-v2-test-pong", _PongOutput)


class MockStorage:
    """Mirrors the real StorageBackend/CAS surface (citypods/storage/s3.py), not an invented
    shape -- enqueue_batch/poll_batch call put_cas/get_bytes on real storage, and a mock that
    doesn't match would let a AttributeError-on-real-storage regression pass silently here."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.cas_capable = True
        self._etag_counter = 0

    def _next_etag(self) -> str:
        self._etag_counter += 1
        return f'"etag-{self._etag_counter}"'

    def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
        self.files[key] = data if isinstance(data, bytes) else str(data).encode("utf-8")
        etag = self._next_etag()
        return f"mem://{key}", etag

    def get_bytes(self, key):
        if key not in self.files:
            return None
        return self.files[key], self._next_etag()

    def exists(self, key):
        return key in self.files

    def delete(self, key):
        self.files.pop(key, None)

    def put_file(self, key, local_path, content_type=None):
        self.files[key] = Path(local_path).read_bytes()
        return "mem://" + key

    def get_file(self, key, local_path):
        if key not in self.files:
            return False
        p = Path(local_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(self.files[key])
        return True

    def list_objects(self, prefix=""):
        for k in sorted(self.files):
            if k.startswith(prefix):
                yield k, None


def _mock_response(status_code=200, json_data=None, headers=None, text=""):
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = json.dumps(json_data or {}).encode("utf-8")
    resp.headers = headers or {"content-type": "application/json"}
    return resp


def _accept_all(url, json=None, headers=None, timeout=None):
    """A mock coordinator that accepts every job, echoing submitted_id == id for a fresh
    submission -- matching workers/llm-dispatch-v2/src/coordinator.js's real response shape."""
    jobs = json.get("jobs", [])
    return _mock_response(
        status_code=200,
        json_data={
            "accepted": [{"id": j["id"], "submitted_id": j["id"]} for j in jobs],
            "rejected": [],
        },
    )


def test_enqueue_batch_submits_jobs_and_persists_payloads_to_b2():
    storage = MockStorage()
    mock_session = MagicMock()
    mock_session.post.side_effect = _accept_all

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
        dispatch_v2_auth_token="secret-v2",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job1 = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "hello"}]},
        recipe_hash="recipe1",
    )
    job2 = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "world"}]},
        recipe_hash="recipe2",
    )

    results = backend.enqueue_batch([job1, job2])
    assert len(results) == 2
    assert all(isinstance(r, JobHandle) for r in results)
    assert results[0].backend == "llm-dispatch-v2"
    assert results[1].backend == "llm-dispatch-v2"
    assert backend._daily_ingest_admitted == 2

    # Check that payloads were written to storage via put_cas (the real storage API)
    stored_payload_keys = [k for k in storage.files if k.startswith("payloads/")]
    assert len(stored_payload_keys) == 2


def test_enqueue_batch_stages_independent_payloads_concurrently():
    class ConcurrentPayloadStorage(MockStorage):
        def __init__(self):
            super().__init__()
            self._lock = threading.Lock()
            self._active_payload_writes = 0
            self.peak_payload_writes = 0

        def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
            if key.startswith("payloads/"):
                with self._lock:
                    self._active_payload_writes += 1
                    self.peak_payload_writes = max(
                        self.peak_payload_writes, self._active_payload_writes
                    )
                threading.Event().wait(0.02)
                with self._lock:
                    self._active_payload_writes -= 1
            return super().put_cas(
                key,
                data,
                content_type,
                if_none_match=if_none_match,
                if_match=if_match,
            )

    storage = ConcurrentPayloadStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://v2.example"
        ),
        http_session=session,
        storage=storage,
    )
    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"payload-{index}"}]},
            recipe_hash=f"payload-{index}",
        )
        for index in range(2)
    ]

    backend.enqueue_batch(jobs)

    assert storage.peak_payload_writes == 2


def test_enqueue_batch_retries_transport_with_the_same_staged_envelope():
    storage = MockStorage()
    session = MagicMock()
    submitted: list[dict] = []

    def post(url, json=None, **_kwargs):
        submitted.append(copy.deepcopy(json))
        if len(submitted) == 1:
            raise requests.ConnectionError("response lost after enqueue")
        job = json["jobs"][0]
        return _mock_response(
            json_data={"accepted": [{"id": job["id"], "submitted_id": job["id"]}], "rejected": []}
        )

    session.post.side_effect = post
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://v2.example"
        ),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "retry"}]},
        recipe_hash="retry-same-envelope",
    )

    result = backend.enqueue_batch([job])

    assert isinstance(result[0], JobHandle)
    assert len(submitted) == 2
    assert submitted[0]["jobs"] == submitted[1]["jobs"]
    assert len([key for key in storage.files if key.startswith("payloads/")]) == 1


def test_v2_schema_correction_stages_corrected_payload_and_acks_source():
    storage = MockStorage()
    storage.put_cas(
        "payloads/job-v2/request.json",
        json.dumps(
            {
                "model": "gemini/gemini-flash-lite",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
            }
        ).encode(),
        "application/json",
    )
    mock_session = MagicMock()
    mock_session.post.return_value = _mock_response(
        json_data={"id": "corrected-v2", "idempotency_key": "source:schema-correction-v2"}
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
            dispatch_v2_auth_token="secret-v2",
        ),
        http_session=mock_session,
        storage=storage,
    )

    corrected = backend.retry_malformed_dispatched(
        JobHandle(
            task="tag",
            recipe_hash="source",
            backend="llm-dispatch-v2",
            ref="job-v2",
            structured_output="dispatch-v2-test-pong",
        )
    )

    assert corrected.backend == "llm-dispatch-v2"
    assert corrected.ref == "corrected-v2"
    retry_request = mock_session.post.call_args_list[0].kwargs["json"]
    corrected_payload = json.loads(storage.files[retry_request["corrected_payload_key"]])
    assert corrected_payload["structured_output"]["name"] == "dispatch-v2-test-pong"
    assert "properties" in corrected_payload["structured_output"]["schema"]
    assert corrected_payload["messages"][-1]["role"] == "user"
    assert "failed local schema validation" in corrected_payload["messages"][-1]["content"]
    assert len(mock_session.post.call_args_list) == 1


def test_enqueue_batch_recovery_failure_names_the_underlying_cause(monkeypatch):
    """A whole-chunk recovery failure must report why it raised.

    The sweeps from 2026-12-02T23:52 spent four hourly runs red with only "enqueue recovery
    batch failed" in the log: _enqueue_batch_with_retry replaced the real exception with a fixed
    string, so whichever pre-submit guard rejected every chapter-title chunk was unnameable.
    """
    import citypods.compute.llm as llm_module

    class _FailingBatchBackend:
        def __init__(self):
            self.calls = 0

        def enqueue_batch(self, jobs):
            self.calls += 1
            raise ValueError("unknown structured-output contract: 'chapter-title-window'")

    # Stay above BATCH_RETRY_ISOLATION_THRESHOLD so this exercises the batched recovery round
    # rather than the singleton fallback, which reports each job's own error.
    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": "x"}]},
            recipe_hash=f"recipe-{index}",
        )
        for index in range(llm_module.BATCH_RETRY_ISOLATION_THRESHOLD + 1)
    ]
    monkeypatch.setattr(llm_module, "_emit_v2_dispatch_event", lambda *_args, **_kwargs: None)

    backend = _FailingBatchBackend()
    results = llm_module._enqueue_batch_with_retry(backend, jobs)

    assert backend.calls == 2  # the initial chunk, then one bounded recovery round
    assert len(results) == len(jobs)
    for result in results:
        assert isinstance(result, LLMBackendError)
        assert "recovery batch failed" in str(result)
        assert "ValueError" in str(result)
        assert "chapter-title-window" in str(result)


def test_enqueue_batch_payload_carries_no_policy_fields_for_the_provider():
    """Regression for the 2026-08-26 incident: enqueue_batch's stored B2 payload is forwarded
    to the provider verbatim by gateway.js's upstreamRequestForRoute() (unlike v1's own ingress,
    which strips these fields via its own allowlist before ever building an upstream request) --
    so any policy/router-only field that leaks into this payload becomes a literal field in the
    HTTP body sent to Gemini/Mistral/etc. Every one of these providers rejected the extra fields
    outright (Mistral: "Extra inputs are not permitted"; Groq: "property 'allow_batch' is
    unsupported"), producing a 100% dispatch failure rate that stayed invisible until AI Gateway
    routing was fixed and its logging became the first thing to ever surface it. v2's protocol
    already carries every field it actually needs (allowed_models/allow_paid) separately, in
    policy_json -- so the stored payload must carry only what a real chat-completions request
    needs."""
    storage = MockStorage()
    mock_session = MagicMock()
    mock_session.post.side_effect = _accept_all

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
        dispatch_v2_auth_token="secret-v2",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job = InferenceJob(
        task="tag",
        inputs={
            "messages": [{"role": "user", "content": "hello"}],
            "llm_policy": LLMRequestPolicy(
                allow_paid=True,
                allow_batch=True,
                allowed_models=("gemini/gemini-3-flash-preview",),
                timeout_class="long",
            ),
        },
        recipe_hash="recipe-policy-leak",
    )

    backend.enqueue_batch([job])

    stored_payload_key = next(k for k in storage.files if k.startswith("payloads/"))
    stored_payload = json.loads(storage.files[stored_payload_key])
    policy_only_fields = {
        "allow_paid",
        "allow_batch",
        "submit_next",
        "timeout_class",
        "allowed_models",
        "input_tokens_estimate",
        "output_token_budget",
        "deadline_at",
    }
    assert not policy_only_fields & stored_payload.keys(), (
        f"stored payload leaked policy-only fields to the provider: "
        f"{policy_only_fields & stored_payload.keys()}"
    )
    assert stored_payload.keys() <= {"model", "messages", "stream", "response_format"}


def test_enqueue_batch_and_poll_batch_work_through_production_routing_storage():
    """Regression test for the 2026-08-18 incident: production wires LiteLLMBackend's storage=
    to citypods.storage.routing.RoutingStorage (B2 primary + R2 coordination), whose
    COORDINATION_PREFIXES deliberately excludes "payloads/"/"results/" (v2 payloads are
    B2-resident by design, not R2 coordination state). Before the fix, _storage_client()
    returned the router itself, so put_cas/get_bytes on a "payloads/" key routed to the B2
    primary and then raised NotImplementedError, because B2 is deliberately marked
    non-cas_capable at the router (real CAS semantics aren't guaranteed there) -- every v2
    enqueue_batch call failed before ever reaching the dispatch Worker, explaining zero
    Cloudflare-side v2 activity despite dispatch_v2_url being correctly configured. This test
    uses the real RoutingStorage (not the flat MockStorage above, which doesn't reproduce the
    prefix-routing gate) to prove enqueue_batch/poll_batch reach the B2 primary directly."""
    from citypods.storage.routing import RoutingStorage

    class FakeB2Primary:
        """Mirrors S3CompatibleStorage's real shape: cas_capable=False is just an advisory
        flag stored on the instance -- put_cas/get_bytes themselves never check it, matching
        citypods/storage/s3.py's S3CompatibleStorage (B2 silently accepts an unconditional
        put_object; it just isn't a real compare-and-swap)."""

        def __init__(self):
            self.name = "b2"
            self.cas_capable = False
            self.files: dict[str, bytes] = {}
            self._etag = 0

        def put_cas(self, key, data, content_type, *, if_none_match=None, if_match=None):
            self.files[key] = data if isinstance(data, bytes) else str(data).encode("utf-8")
            self._etag += 1
            return f"mem://{key}", f'"etag-{self._etag}"'

        def get_bytes(self, key):
            if key not in self.files:
                return None
            self._etag += 1
            return self.files[key], f'"etag-{self._etag}"'

        def exists(self, key):
            return key in self.files

        def delete(self, key):
            self.files.pop(key, None)

        def put_file(self, key, local_path, content_type=None):
            self.files[key] = Path(local_path).read_bytes()
            return "mem://" + key

        def get_file(self, key, local_path):
            if key not in self.files:
                return False
            p = Path(local_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(self.files[key])
            return True

        def list_objects(self, prefix=""):
            for k in sorted(self.files):
                if k.startswith(prefix):
                    yield k, None

    class FakeR2Coordination(FakeB2Primary):
        def __init__(self):
            super().__init__()
            self.name = "r2"
            self.cas_capable = True

    primary = FakeB2Primary()
    coordination = FakeR2Coordination()
    routing_storage = RoutingStorage(primary=primary, coordination=coordination)
    assert routing_storage.cas_capable is True  # router-level flag: R2 coordination present

    mock_session = MagicMock()
    mock_session.post.side_effect = _accept_all
    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=routing_storage)

    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "hello"}]},
        recipe_hash="recipe-routing-1",
    )
    results = backend.enqueue_batch([job])
    assert len(results) == 1
    assert isinstance(results[0], JobHandle)

    # The payload landed on the B2 primary directly, not the R2 coordination backend -- and not
    # nowhere (silently swallowed).
    stored_keys = [k for k in primary.files if k.startswith("payloads/")]
    assert len(stored_keys) == 1
    assert not any(k.startswith("payloads/") for k in coordination.files)

    # poll_batch's result read must reach the same B2 primary the Worker itself would use.
    handle = results[0]
    result_key = f"results/{handle.ref}/response.json"
    primary.files[result_key] = json.dumps({"choices": [{"message": {"content": "hi"}}]}).encode(
        "utf-8"
    )

    def mock_poll(url, json=None, headers=None, timeout=None):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [{"id": handle.ref, "state": "completed", "result_key": result_key}]
            },
        )

    mock_session.post.side_effect = mock_poll
    polled = backend.poll_batch([handle])
    assert len(polled) == 1
    result = polled[handle.ref]
    assert isinstance(result, JobResult)
    assert result.output == {"choices": [{"message": {"content": "hi"}}]}


def test_enqueue_batch_requires_cas_capable_storage():
    mock_session = MagicMock()
    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=None)

    job = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "hello"}]}, recipe_hash="r1"
    )
    with pytest.raises(LLMBackendError, match="CAS-capable"):
        backend.enqueue_batch([job])
    mock_session.post.assert_not_called()


def test_enqueue_batch_cached_results():
    storage = MockStorage()
    mock_session = MagicMock()

    cached_result = JobResult(
        task="tag",
        recipe_hash="recipe_cached",
        output={"tags": ["civic", "budget"]},
        model="gemini/gemini-3-flash-preview",
    )
    from citypods.compute.llm_deferred import write_deferred

    write_deferred(storage, "recipe_cached", cached_result)

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "hello"}]},
        recipe_hash="recipe_cached",
    )

    results = backend.enqueue_batch([job])
    assert len(results) == 1
    assert isinstance(results[0], JobResult)
    assert results[0].output == {"tags": ["civic", "budget"]}
    # No HTTP call made
    mock_session.post.assert_not_called()


def test_enqueue_batch_client_side_throttling():
    storage = MockStorage()
    mock_session = MagicMock()
    mock_session.post.side_effect = _accept_all

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
        daily_ingest_cap=1,
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job1 = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "test1"}]}, recipe_hash="r1"
    )
    job2 = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "test2"}]}, recipe_hash="r2"
    )

    results1 = backend.enqueue_batch([job1])
    assert isinstance(results1[0], JobHandle)
    assert results1[0].backend == "llm-dispatch-v2"
    assert backend._daily_ingest_admitted == 1

    # Second batch should be throttled client-side without HTTP request
    mock_session.post.reset_mock()
    results2 = backend.enqueue_batch([job2])
    assert isinstance(results2[0], JobHandle)
    assert results2[0].deferred_request is not None
    mock_session.post.assert_not_called()


def test_enqueue_batch_server_rejections():
    storage = MockStorage()
    mock_session = MagicMock()

    def mock_post(url, json=None, headers=None, timeout=None):
        jobs = json.get("jobs", [])
        return _mock_response(
            status_code=200,
            json_data={
                "accepted": [],
                "rejected": [{"id": j["id"], "reason": "daily_cap_exceeded"} for j in jobs],
            },
        )

    mock_session.post.side_effect = mock_post

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "test"}]}, recipe_hash="r1"
    )
    results = backend.enqueue_batch([job])
    assert isinstance(results[0], JobHandle)
    assert results[0].deferred_request is not None
    assert backend._daily_ingest_exhausted is True


@pytest.mark.parametrize(
    "reason",
    ["purpose_write_budget_exceeded", "ingress_write_budget_reserved"],
)
def test_enqueue_batch_defers_per_purpose_capacity_rejections(reason):
    storage = MockStorage()
    session = MagicMock()

    def mock_post(url, json=None, headers=None, timeout=None):
        jobs = json.get("jobs", [])
        return _mock_response(
            status_code=200,
            json_data={
                "accepted": [],
                "rejected": [{"id": job["id"], "reason": reason} for job in jobs],
            },
        )

    session.post.side_effect = mock_post
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "try tomorrow"}]},
        recipe_hash=f"capacity-{reason}",
    )

    result = backend.enqueue_batch([job])

    assert isinstance(result[0], JobHandle)
    assert result[0].deferred_request is not None
    assert result[0].ref.startswith(f"deferred-{reason}-")
    assert backend._daily_ingest_exhausted is False
    assert any(key.startswith("state/llm_deferred/") for key in storage.files)


def test_a_full_purpose_queue_stops_the_process_asking_for_that_purpose():
    """After one `purpose_queue_full`, later jobs for the lane make no request at all.

    Every refused request costs the Worker a count of the lane's queued rows, so retrying a full
    lane once per job multiplied a bounded queue into millions of Durable Object row reads.
    """
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = lambda url, json=None, **_kw: _mock_response(
        status_code=200,
        json_data={
            "accepted": [],
            "rejected": [{"id": job["id"], "reason": "purpose_queue_full"} for job in json["jobs"]],
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )

    def job(recipe, purpose):
        return InferenceJob(
            task="tag",
            inputs={
                "messages": [{"role": "user", "content": "meeting text"}],
                "llm_policy": LLMRequestPolicy(purpose=purpose),
            },
            recipe_hash=recipe,
        )

    first = backend.enqueue_batch([job("t1", "chapter-titles")])
    assert first[0].ref.startswith("deferred-purpose_queue_full-")
    assert backend._ingest_closed_purposes == {"chapter-titles"}
    assert backend._daily_ingest_exhausted is False
    posts = session.post.call_count

    later = backend.enqueue_batch([job("t2", "chapter-titles"), job("t3", "chapter-titles")])
    assert all(isinstance(h, JobHandle) and h.deferred_request is not None for h in later)
    assert session.post.call_count == posts  # no request was built for the closed lane

    # Another lane in the same process is unaffected.
    backend.enqueue_batch([job("o1", "chapter-agenda")])
    assert session.post.call_count == posts + 1


def test_a_closed_purpose_keeps_an_in_flight_handle_and_the_structured_contract():
    """Closure must not disturb work it does not own, and must not drop a job's schema.

    A recipe whose submission the registry already holds is still running at the Worker: replacing
    its handle with a synthetic one would submit it twice (and could overwrite the pending record).
    A genuinely new recipe takes the closure path, where the handle has to carry
    `structured_output` -- `_reconcile_deferred` rebuilds the job from that handle, so without it
    the retried reply would skip structured-result validation.
    """
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = lambda url, json=None, **_kw: _mock_response(
        status_code=200,
        json_data={
            "accepted": [],
            "rejected": [
                {"id": job["id"], "reason": "purpose_write_budget_exceeded"} for job in json["jobs"]
            ],
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )

    def job(recipe, purpose="r6-moments"):
        return InferenceJob(
            task="tag",
            inputs={
                "messages": [{"role": "user", "content": "meeting text"}],
                "llm_policy": LLMRequestPolicy(purpose=purpose),
                "structured_output": "dispatch-v2-test-pong",
            },
            recipe_hash=recipe,
        )

    backend.enqueue_batch([job("m1")])
    assert backend._ingest_closed_purposes == {"r6-moments"}

    in_flight = JobHandle(
        task="tag",
        recipe_hash="live",
        backend="llm-dispatch-v2",
        ref="v2-live",
        structured_output="dispatch-v2-test-pong",
    )
    write_deferred(storage, "live", in_flight)

    live = backend.enqueue_batch([job("live")])[0]
    assert isinstance(live, JobHandle)
    assert live.ref == "v2-live"
    assert live.deferred_request is None

    fresh = backend.enqueue_batch([job("fresh")])[0]
    assert isinstance(fresh, JobHandle)
    assert fresh.deferred_request is not None
    assert fresh.structured_output == "dispatch-v2-test-pong"


def test_a_spent_purpose_stops_staging_but_other_purposes_keep_submitting():
    """A budget rejection closes that lane only, and closed means no further staging.

    One `build` submits several lanes' stages through this same backend, so closing the whole
    process would drop another lane's work for the day; but leaving the spent lane open makes
    every later call pay for a payload upload the Worker has already said it will refuse (the
    sweep did that for its whole backlog, ~85 s of B2 writes per 1,000-job chunk).
    """
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = lambda url, json=None, **_kw: _mock_response(
        status_code=200,
        json_data={
            "accepted": [],
            "rejected": [
                {"id": job["id"], "reason": "purpose_write_budget_exceeded"} for job in json["jobs"]
            ],
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )

    def job(recipe, purpose):
        return InferenceJob(
            task="tag",
            inputs={
                "messages": [{"role": "user", "content": "meeting text"}],
                "llm_policy": LLMRequestPolicy(purpose=purpose),
            },
            recipe_hash=recipe,
        )

    first = backend.enqueue_batch([job("m1", "r6-moments")])
    assert isinstance(first[0], JobHandle) and first[0].deferred_request is not None
    assert backend._ingest_closed_purposes == {"r6-moments"}
    assert backend._daily_ingest_exhausted is False
    assert session.post.call_count == 1
    staged = len(storage.files)

    # Same lane again: still a retryable deferred handle, but no request and no new upload.
    again = backend.enqueue_batch([job("m2", "r6-moments")])
    assert isinstance(again[0], JobHandle) and again[0].deferred_request is not None
    assert session.post.call_count == 1
    assert len(storage.files) == staged

    # A different lane in the same process is unaffected.
    other = backend.enqueue_batch([job("t1", "topic-tags:tagger")])
    assert isinstance(other[0], JobHandle) and other[0].deferred_request is not None
    assert session.post.call_count == 2


@pytest.mark.parametrize(
    "reason",
    ["model_not_in_lane", "purpose_not_registered", "route_id_not_in_model_pool"],
)
def test_a_lane_registry_rejection_is_reported_as_terminal(reason):
    """These cannot be cleared by resubmitting the same immutable record (see the sweep, which
    retires it so the producer re-plans), so they are typed apart from a transport failure."""
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = lambda url, json=None, **_kw: _mock_response(
        status_code=200,
        json_data={
            "accepted": [],
            "rejected": [{"id": job["id"], "reason": reason} for job in json["jobs"]],
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "x"}]}, recipe_hash="stale"
    )

    result = backend.enqueue_batch([job])[0]

    assert isinstance(result, LLMDispatchRejectedError)
    assert isinstance(result, LLMBackendError)
    assert result.reason == reason
    # Terminal for the record, not for its lane's budget: nothing is closed by it.
    assert backend._ingest_closed_purposes == set()
    assert backend._daily_ingest_exhausted is False


def test_enqueue_batch_mixed_accepted_and_rejected():
    storage = MockStorage()
    mock_session = MagicMock()

    def mock_post(url, json=None, headers=None, timeout=None):
        jobs = json.get("jobs", [])
        accepted = [{"id": jobs[0]["id"], "submitted_id": jobs[0]["id"]}]
        rejected = [{"id": jobs[1]["id"], "reason": "idempotency_conflict"}]
        return _mock_response(
            status_code=200, json_data={"accepted": accepted, "rejected": rejected}
        )

    mock_session.post.side_effect = mock_post

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job1 = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "ok"}]}, recipe_hash="r1"
    )
    job2 = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "conflict"}]}, recipe_hash="r2"
    )

    results = backend.enqueue_batch([job1, job2])
    assert isinstance(results[0], JobHandle)
    assert isinstance(results[1], LLMBackendError)
    assert "idempotency conflict" in str(results[1])


def test_an_in_flight_job_rejected_as_a_conflict_keeps_its_existing_pending_handle():
    # Across a payload-shape change (e.g. the schema-only v2 payload), a job still leased under
    # its old payload is refused with idempotency_conflict. The item must keep following the
    # handle it already has -- the running attempt completes and is polled -- not fail the run.
    from citypods.compute.llm_deferred import write_deferred

    storage = MockStorage()
    pending = JobHandle(
        task="tag", recipe_hash="r-inflight", backend="llm-dispatch-v2", ref="old-id"
    )
    write_deferred(storage, "r-inflight", pending)
    mock_session = MagicMock()

    def mock_post(url, json=None, headers=None, timeout=None):
        jobs = json.get("jobs", [])
        rejected = [{"id": job["id"], "reason": "idempotency_conflict"} for job in jobs]
        return _mock_response(status_code=200, json_data={"accepted": [], "rejected": rejected})

    mock_session.post.side_effect = mock_post
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=mock_session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "x"}]},
        recipe_hash="r-inflight",
    )

    [result] = backend.enqueue_batch([job])
    assert isinstance(result, JobHandle)
    assert result.ref == "old-id"


def test_enqueue_batch_idempotent_replay_uses_canonical_id_as_ref():
    # The coordinator returns the ORIGINAL row's id on a replay, distinct from the fresh id this
    # client always generates -- enqueue_batch must match on submitted_id and use the returned
    # canonical id as the JobHandle ref, not its own freshly-generated job_id.
    storage = MockStorage()
    mock_session = MagicMock()

    def mock_post(url, json=None, headers=None, timeout=None):
        jobs = json.get("jobs", [])
        submitted_id = jobs[0]["id"]
        return _mock_response(
            status_code=200,
            json_data={
                "accepted": [{"id": "original-canonical-id", "submitted_id": submitted_id}],
                "rejected": [],
            },
        )

    mock_session.post.side_effect = mock_post

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    job = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "retry"}]}, recipe_hash="r1"
    )
    results = backend.enqueue_batch([job])
    assert isinstance(results[0], JobHandle)
    assert results[0].ref == "original-canonical-id"


def test_poll_batch_fetches_completed_results_from_b2():
    storage = MockStorage()
    mock_session = MagicMock()

    # Store completed result in mock storage via the real put_cas API
    storage.put_cas(
        "results/j1/lt1.json",
        json.dumps({"choices": [{"message": {"content": "completed result"}}]}).encode("utf-8"),
        "application/json",
    )

    mock_session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "j1",
                    "state": "completed",
                    "result_key": "results/j1/lt1.json",
                    "route_id": "gemini_3_flash_preview_primary",
                    "attempts": 1,
                },
                {"id": "j2", "state": "queued", "result_key": None, "attempts": 0},
            ]
        },
    )

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    h1 = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")
    h2 = JobHandle(task="tag", recipe_hash="r2", backend="llm-dispatch-v2", ref="j2")

    poll_results = backend.poll_batch([h1, h2])
    assert "j1" in poll_results
    assert isinstance(poll_results["j1"], JobResult)
    assert poll_results["j1"].route_id == "gemini_3_flash_preview_primary"
    assert poll_results["j1"].upstream_model == "gemini-3-flash-preview"
    assert poll_results["j1"].output == {"choices": [{"message": {"content": "completed result"}}]}
    assert poll_results["j2"] is None


def test_poll_batch_chunks_more_than_one_thousand_v2_handles():
    """The Worker caps poll bodies at 1,000 ids, including the deferred-sweep path."""
    storage = MockStorage()
    poll_sizes = []

    def _poll(_url, json=None, **_kwargs):
        poll_sizes.append(len(json["ids"]))
        return _mock_response(status_code=200, json_data={"statuses": []})

    session = MagicMock()
    session.post.side_effect = _router({":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handles = [
        JobHandle(
            task="tag",
            recipe_hash=f"recipe-poll-{index}",
            backend="llm-dispatch-v2",
            ref=f"poll-{index}",
        )
        for index in range(1001)
    ]

    results = backend.poll_batch(handles)

    assert poll_sizes == [1000, 1]
    assert len(results) == len(handles)
    assert all(isinstance(result, LLMBackendError) for result in results.values())


def test_poll_batch_isolates_a_failed_chunk_from_sibling_chunks():
    """A failed 1,000-handle request does not prevent a later chunk from being observed."""
    storage = MockStorage()
    poll_sizes = []

    def _poll(_url, json=None, **_kwargs):
        ids = json["ids"]
        poll_sizes.append(len(ids))
        if len(ids) == 1000:
            return _mock_response(
                status_code=503,
                json_data={"detail": "sensitive upstream response body"},
            )
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [{"id": ref, "state": "queued", "result_key": None} for ref in ids]
            },
        )

    session = MagicMock()
    session.post.side_effect = _router({":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handles = [
        JobHandle(
            task="tag",
            recipe_hash=f"recipe-poll-failure-{index}",
            backend="llm-dispatch-v2",
            ref=f"poll-failure-{index}",
        )
        for index in range(1001)
    ]

    results = backend.poll_batch(handles)

    assert poll_sizes == [1000, 1]
    assert len(results) == len(handles)
    assert isinstance(results["poll-failure-0"], LLMBackendError)
    assert results["poll-failure-1000"] is None
    assert "sensitive upstream response body" not in str(results["poll-failure-0"])


def test_poll_batch_returns_terminal_error_for_failed_job():
    """A coordinator terminal status becomes an item-level terminal error without raising."""
    storage = MockStorage()
    mock_session = MagicMock()

    mock_session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "j1",
                    "state": "failed",
                    "error": "sensitive provider response body",
                    "attempts": 3,
                    "terminal_diagnostic": {"status": 400, "failure_class": "request_defect"},
                }
            ]
        },
    )

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    h1 = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")

    results = backend.poll_batch([h1])
    assert isinstance(results["j1"], LLMDispatchTerminalError)
    assert "failed permanently" in str(results["j1"])
    assert "sensitive provider response body" not in str(results["j1"])
    assert results["j1"].diagnostic == {"status": 400, "failure_class": "request_defect"}


@pytest.mark.parametrize("reason", ["route_retired", "unadmissible"])
def test_poll_and_single_reconcile_preserve_structural_terminal_metadata(reason):
    session = MagicMock()
    session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "retired",
                    "state": "failed",
                    "terminal_reason": reason,
                    "terminal_catalog_digest": "catalog-v2",
                }
            ],
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://dispatch-v2.example.com"
        ),
        http_session=session,
        storage=MockStorage(),
    )
    handle = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="retired")
    result = backend.poll_batch([handle])[handle.ref]
    assert isinstance(result, LLMDispatchTerminalError)
    assert result.structural
    assert result.terminal_reason == reason
    assert result.terminal_catalog_digest == "catalog-v2"
    with pytest.raises(LLMDispatchTerminalError) as exc:
        backend.reconcile(handle)
    assert exc.value.terminal_reason == reason
    assert exc.value.terminal_catalog_digest == "catalog-v2"


@pytest.mark.parametrize(
    ("reason", "digest"),
    [
        (None, None),
        ("future_reason", "digest"),
        ("route_retired", None),
        ("unadmissible", ""),
        (["route_retired"], {}),
    ],
)
def test_incomplete_or_unknown_terminal_metadata_remains_generic(reason, digest):
    error = LLMDispatchTerminalError(
        "terminal", terminal_reason=reason, terminal_catalog_digest=digest
    )
    assert not error.structural


def test_poll_batch_missing_result_bytes_stays_pending_not_cached_empty():
    # A completed state whose result_key isn't (yet) readable from storage must NOT be cached as
    # an empty JobResult -- write_deferred never downgrades a completed record, so an empty
    # result would be permanent. It must be reported as still-pending (None) instead.
    storage = MockStorage()
    mock_session = MagicMock()

    mock_session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "j1",
                    "state": "completed",
                    "result_key": "results/j1/missing.json",
                    "attempts": 1,
                }
            ]
        },
    )

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    h1 = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")
    poll_results = backend.poll_batch([h1])
    assert poll_results["j1"] is None

    from citypods.compute.llm_deferred import look_up_deferred

    # Nothing was ever persisted for this recipe_hash -- it must remain resolvable later, not
    # permanently stuck as an empty completed record.
    assert look_up_deferred(storage, "r1") is None


def test_poll_batch_validates_structured_output_and_preserves_sibling_results():
    storage = MockStorage()
    mock_session = MagicMock()

    storage.put_cas(
        "results/j-good/lt1.json",
        json.dumps({"choices": [{"message": {"content": '{"pong": true}'}}]}).encode("utf-8"),
        "application/json",
    )
    storage.put_cas(
        "results/j-bad/lt1.json",
        json.dumps({"choices": [{"message": {"content": "not json"}}]}).encode("utf-8"),
        "application/json",
    )

    mock_session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "j-good",
                    "state": "completed",
                    "result_key": "results/j-good/lt1.json",
                    "attempts": 1,
                },
                {
                    "id": "j-bad",
                    "state": "completed",
                    "result_key": "results/j-bad/lt1.json",
                    "attempts": 1,
                },
            ]
        },
    )

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    h_good = JobHandle(
        task="tag",
        recipe_hash="r-good",
        backend="llm-dispatch-v2",
        ref="j-good",
        structured_output="dispatch-v2-test-pong",
    )
    h_bad = JobHandle(
        task="tag",
        recipe_hash="r-bad",
        backend="llm-dispatch-v2",
        ref="j-bad",
        structured_output="dispatch-v2-test-pong",
    )

    results = backend.poll_batch([h_good, h_bad])
    assert isinstance(results["j-good"], JobResult)
    assert isinstance(results["j-bad"], LLMStructuredOutputError)


def test_poll_batch_classifies_an_upstream_error_passthrough_distinctly():
    """A stored "completed" v2 result that is actually a provider/gateway error object -- e.g.
    Airforce's HTTP 200 body {"error": {"message": "the provider refused this request (HTTP
    524)", ...}} when its own upstream times out (confirmed live 2026-09, 413 of 6,561 stored
    results during an outage) -- must resolve to LLMUpstreamPassthroughError, not the generic
    LLMStructuredOutputError. scripts/llm_deferred_sweep.py's recover_terminal keys off exactly
    this distinction to skip a nonsensical "fix your JSON" corrective retry for a request the
    model never even answered."""
    storage = MockStorage()
    mock_session = MagicMock()

    storage.put_cas(
        "results/j-airforce/lt1.json",
        json.dumps(
            {
                "error": {
                    "message": "the provider refused this request (HTTP 524)",
                    "type": "upstream_error",
                    "code": "524",
                }
            }
        ).encode("utf-8"),
        "application/json",
    )

    mock_session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "j-airforce",
                    "state": "completed",
                    "result_key": "results/j-airforce/lt1.json",
                    "attempts": 1,
                },
            ]
        },
    )

    config = LLMBackendConfig(
        model="openai/gpt-oss-120b",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    h_airforce = JobHandle(
        task="tag",
        recipe_hash="r-airforce",
        backend="llm-dispatch-v2",
        ref="j-airforce",
        structured_output="dispatch-v2-test-pong",
    )

    results = backend.poll_batch([h_airforce])
    assert isinstance(results["j-airforce"], LLMUpstreamPassthroughError)
    assert isinstance(results["j-airforce"], LLMDispatchTerminalError)
    assert not isinstance(results["j-airforce"], LLMStructuredOutputError)

    from citypods.compute.llm_deferred import look_up_deferred

    # write_deferred must never have run for this recipe -- the error object is not a completion.
    assert look_up_deferred(storage, "r-airforce") is None


def _router(routes: dict):
    """Route a mocked session's POST calls by URL suffix -- lets a single mock_session simulate
    both the enqueue-batch and poll-batch endpoints dispatch_job_batch calls in sequence."""

    def _ack_default(url, json=None, **_kw):
        # Every poll-batch that resolves a completed job now also emits a consumption ack
        # (review/44 "Consumption ack"). It is a best-effort side channel, so default it here
        # rather than making each unrelated test declare a route for it; a test that is actually
        # about acking supplies its own ":ack-batch" handler, which replaces this one.
        return _mock_response(
            status_code=200, json_data={"acked": (json or {}).get("ids", []), "ignored": []}
        )

    def _retire_default(url, json=None, **_kw):
        # Consumption-based retirement (tier 3). Default: the Worker retires nothing, which is
        # exactly an older Worker's behaviour -- every consumed job falls back to the plain ack,
        # so tests about acking keep their expectations. A retire test supplies its own handler.
        items = (json or {}).get("items", [])
        return _mock_response(
            status_code=200, json_data={"retired": [], "ignored": [i["id"] for i in items]}
        )

    resolved = {":ack-batch": _ack_default, ":retire-batch": _retire_default, **routes}

    def _post(url, json=None, headers=None, timeout=None):
        for suffix, handler in resolved.items():
            if url.endswith(suffix):
                return handler(url, json=json, headers=headers, timeout=timeout)
        raise AssertionError(f"unexpected POST to {url}")

    return _post


def test_dispatch_job_batch_submits_all_jobs_in_one_call_and_reconciles_pending():
    """The actual point of this function (see review/44's 2026-08-18 incident retrospective): N
    jobs must produce exactly one enqueue-batch call and, for any still-pending v2 handle, exactly
    one poll-batch call -- not N of each."""
    storage = MockStorage()
    enqueue_calls = []
    poll_calls = []

    def _enqueue(url, json=None, **_kw):
        enqueue_calls.append(json)
        return _accept_all(url, json=json)

    def _poll(url, json=None, **_kw):
        poll_calls.append(json)
        ids = json.get("ids", [])
        # Resolve only the first id; the second stays pending, matching a real still-in-flight
        # handle -- proves per-handle results are mapped back correctly, not just "all resolved".
        statuses = [
            {"id": ids[0], "state": "completed", "result_key": f"results/{ids[0]}.json"},
            *({"id": ref, "state": "queued", "result_key": None} for ref in ids[1:]),
        ]
        storage.put_cas(
            f"results/{ids[0]}.json",
            _json_module.dumps({"choices": [{"message": {"content": "resolved"}}]}).encode("utf-8"),
            "application/json",
        )
        return _mock_response(status_code=200, json_data={"statuses": statuses})

    mock_session = MagicMock()
    mock_session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _poll})

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"job {i}"}]},
            recipe_hash=f"recipe-batch-{i}",
        )
        for i in range(2)
    ]

    results = dispatch_job_batch(backend, jobs)

    assert len(enqueue_calls) == 1
    assert len(enqueue_calls[0]["jobs"]) == 2
    assert len(poll_calls) == 1
    assert len(poll_calls[0]["ids"]) == 2

    assert len(results) == 2
    assert isinstance(results[0], JobResult)
    assert isinstance(results[1], JobHandle)


def test_dispatch_job_batch_retries_large_unknown_enqueue_set_as_one_batch():
    """A partial enqueue response retries six unknown jobs together, not as six singletons."""
    storage = MockStorage()
    enqueue_sizes = []
    poll_sizes = []

    def _enqueue(url, json=None, **_kw):
        jobs = json["jobs"]
        enqueue_sizes.append(len(jobs))
        if len(enqueue_sizes) == 1:
            return _mock_response(
                status_code=200,
                json_data={
                    "accepted": [{"id": job["id"], "submitted_id": job["id"]} for job in jobs[:2]],
                    "rejected": [],
                },
            )
        return _accept_all(url, json=json)

    def _poll(_url, json=None, **_kw):
        poll_sizes.append(len(json["ids"]))
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {"id": ref, "state": "queued", "result_key": None} for ref in json["ids"]
                ]
            },
        )

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"job {index}"}]},
            recipe_hash=f"retry-enqueue-{index}",
        )
        for index in range(8)
    ]

    results = dispatch_job_batch(backend, jobs)

    assert enqueue_sizes == [8, 6]
    assert poll_sizes == [8]
    assert all(isinstance(result, JobHandle) for result in results)


def test_dispatch_job_batch_retries_large_unknown_poll_set_as_one_batch():
    """A partial poll response retries six unknown handles together, not as six singletons."""
    storage = MockStorage()
    poll_sizes = []

    def _poll(_url, json=None, **_kw):
        ids = json["ids"]
        poll_sizes.append(len(ids))
        visible = ids if len(ids) == 6 else ids[:2]
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [{"id": ref, "state": "queued", "result_key": None} for ref in visible]
            },
        )

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _accept_all, ":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"job {index}"}]},
            recipe_hash=f"retry-poll-{index}",
        )
        for index in range(8)
    ]

    results = dispatch_job_batch(backend, jobs)

    assert poll_sizes == [8, 6]
    assert len(results) == 8
    assert all(isinstance(result, JobHandle) for result in results)


def test_dispatch_job_batch_keeps_handle_when_small_poll_recovery_is_still_unknown():
    """Repeated omitted statuses leave accepted work pending rather than reporting failure."""
    storage = MockStorage()
    poll_sizes = []

    def _poll(_url, json=None, **_kw):
        poll_sizes.append(len(json["ids"]))
        return _mock_response(status_code=200, json_data={"statuses": []})

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _accept_all, ":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"job {index}"}]},
            recipe_hash=f"retry-poll-unknown-{index}",
        )
        for index in range(2)
    ]

    results = dispatch_job_batch(backend, jobs)

    assert poll_sizes == [2, 1, 1]
    assert all(isinstance(result, JobHandle) for result in results)


def test_batching_dispatch_backend_collects_queue_only_jobs_until_flush():
    """A lane can return pending per-item handles while issuing one v2 batch per run."""
    storage = MockStorage()
    enqueue_calls = []
    poll_calls = []

    def _enqueue(url, json=None, **_kw):
        enqueue_calls.append(json)
        return _accept_all(url, json=json)

    def _poll(url, json=None, **_kw):
        poll_calls.append(json)
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {"id": ref, "state": "queued", "result_key": None}
                    for ref in json.get("ids", [])
                ]
            },
        )

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3.6-flash",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    batching = BatchingDispatchBackend(backend)
    jobs = [
        InferenceJob(
            task="moment-extraction",
            inputs={
                "messages": [{"role": "user", "content": f"moment {index}"}],
                "llm_policy": LLMRequestPolicy(queue_only=True),
            },
            recipe_hash=f"moment-recipe-{index}",
        )
        for index in range(3)
    ]

    handles = [batching.run_inference(job) for job in jobs]
    assert all(isinstance(handle, JobHandle) for handle in handles)
    assert all(handle.ref.startswith("batch-pending:") for handle in handles)
    assert batching.queued_count == 3
    session.post.assert_not_called()

    results = batching.flush()

    assert len(results) == 3
    assert len(enqueue_calls) == 1
    assert len(enqueue_calls[0]["jobs"]) == 3
    assert poll_calls == []
    assert all(isinstance(outcome.result, JobHandle) for outcome in results)
    assert all(not outcome.result.ref.startswith("batch-pending:") for outcome in results)
    assert [outcome.job.recipe_hash for outcome in results] == [job.recipe_hash for job in jobs]
    assert batching.queued_count == 0


@pytest.mark.parametrize("poll_error", [LLMDispatchTerminalError, LLMStructuredOutputError])
def test_collector_keeps_accepted_job_durable_for_failure_reconciliation(poll_error):
    """R6 #13: accepted jobs with bad results are not failed submissions."""
    from citypods.compute.llm import PerModelBatchingBackends
    from citypods.compute.llm_deferred import look_up_deferred

    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _accept_all})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3.6-flash",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    backend.poll_batch = MagicMock(
        side_effect=lambda handles: {handle.ref: poll_error("bad result") for handle in handles}
    )
    job = InferenceJob(
        task="moment-extraction",
        inputs={
            "messages": [{"role": "user", "content": "meeting"}],
            "llm_policy": LLMRequestPolicy(queue_only=True),
        },
        recipe_hash="moment-accepted-bad-result",
    )
    collector = BatchingDispatchBackend(backend)
    collector.run_inference(job)
    outcomes = collector.flush()

    assert PerModelBatchingBackends.submission_errors(outcomes) == []
    handle = outcomes[0].result
    assert isinstance(handle, JobHandle)
    restored = look_up_deferred(storage, job.recipe_hash)
    assert restored.ref == handle.ref
    assert restored.structured_output == "moment-extraction"
    backend.poll_batch.assert_not_called()
    # The same error remains observable by the existing reconciliation path.
    assert isinstance(backend.poll_batch([handle])[handle.ref], poll_error)


def test_batching_dispatch_backend_collects_dispatch_job_batch_calls_until_flush():
    """Chapter stages use dispatch_job_batch rather than run_inference directly."""
    storage = MockStorage()
    enqueue_calls = []

    def _enqueue(url, json=None, **_kw):
        enqueue_calls.append(json)
        return _accept_all(url, json=json)

    def _poll(*_args, **_kwargs):
        return _mock_response(status_code=200, json_data={})

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    batching = BatchingDispatchBackend(backend)
    jobs = [
        InferenceJob(
            task="agenda-item-extract",
            inputs={
                "messages": [{"role": "user", "content": f"agenda {index}"}],
                "llm_policy": LLMRequestPolicy(queue_only=True),
            },
            recipe_hash=f"recipe-stage-{index}",
        )
        for index in range(2)
    ]

    provisional = dispatch_job_batch(batching, jobs)

    assert all(isinstance(result, JobHandle) for result in provisional)
    assert all(result.ref.startswith("batch-pending:") for result in provisional)
    session.post.assert_not_called()

    batching.flush()

    assert len(enqueue_calls) == 1
    assert len(enqueue_calls[0]["jobs"]) == 2


def test_batching_dispatch_backend_pairs_a_rejected_job_with_its_exception():
    """A mixed bulk response preserves the accepted handle and the rejected recipe."""
    storage = MockStorage()

    def _enqueue(url, json=None, **_kw):
        jobs = json.get("jobs", [])
        if len(jobs) > 1:
            return _mock_response(
                status_code=200,
                json_data={
                    "accepted": [{"id": jobs[0]["id"], "submitted_id": jobs[0]["id"]}],
                    "rejected": [{"id": jobs[1]["id"], "reason": "idempotency_conflict"}],
                },
            )
        job = jobs[0]
        if job["idempotency_key"].startswith("recipe-batch-rejected:"):
            return _mock_response(
                status_code=200,
                json_data={
                    "accepted": [],
                    "rejected": [{"id": job["id"], "reason": "idempotency_conflict"}],
                },
            )
        return _accept_all(url, json=json)

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _accept_all})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    jobs = [
        InferenceJob(
            task="tag",
            inputs={
                "messages": [{"role": "user", "content": recipe_hash}],
                "llm_policy": LLMRequestPolicy(queue_only=True),
            },
            recipe_hash=recipe_hash,
        )
        for recipe_hash in ("recipe-batch-accepted", "recipe-batch-rejected")
    ]
    batching = BatchingDispatchBackend(backend)
    for job in jobs:
        batching.run_inference(job)

    outcomes = batching.flush()

    assert isinstance(outcomes[0], BatchDispatchOutcome)
    assert isinstance(outcomes[0].result, JobHandle)
    assert outcomes[1].job.recipe_hash == "recipe-batch-rejected"
    assert isinstance(outcomes[1].result, LLMBackendError)


def test_dispatch_job_batch_returns_empty_list_for_no_jobs():
    storage = MockStorage()
    mock_session = MagicMock()
    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://dispatch-v2.example.com"
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    assert dispatch_job_batch(backend, []) == []
    mock_session.post.assert_not_called()


def test_dispatch_job_batch_isolates_a_small_whole_batch_failure():
    """A small whole-request failure still gets per-job isolation after one recovery attempt."""
    storage = MockStorage()
    call_count = {"enqueue": 0}

    def _enqueue(url, json=None, **_kw):
        jobs = json.get("jobs", [])
        call_count["enqueue"] += 1
        if len(jobs) > 1:
            raise requests.RequestException("batch transport failure")
        return _accept_all(url, json=json)

    def _poll(_url, json=None, **_kw):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {"id": ref, "state": "queued", "result_key": None}
                    for ref in json.get("ids", [])
                ]
            },
        )

    mock_session = MagicMock()
    mock_session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _poll})

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://dispatch-v2.example.com"
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"job {i}"}]},
            recipe_hash=f"recipe-isolate-{i}",
        )
        for i in range(2)
    ]

    results = dispatch_job_batch(backend, jobs)

    # One same-envelope transport retry precedes the existing singleton recovery for a small
    # unresolved batch.
    assert call_count["enqueue"] == 2 + len(jobs)
    assert len(results) == 2
    assert all(isinstance(r, JobHandle) for r in results)


def test_dispatch_job_batch_does_not_poll_a_capacity_deferral():
    storage = MockStorage()
    calls = {"enqueue": 0, "poll": 0}

    def _enqueue(_url, json=None, **_kw):
        calls["enqueue"] += 1
        return _mock_response(
            status_code=200,
            json_data={
                "accepted": [],
                "rejected": [
                    {
                        "id": job["id"],
                        "reason": "purpose_write_budget_exceeded",
                    }
                    for job in json["jobs"]
                ],
            },
        )

    def _poll(*_args, **_kwargs):
        calls["poll"] += 1
        return _mock_response(status_code=200, json_data={"statuses": []})

    session = MagicMock()
    session.post.side_effect = _router({":enqueue-batch": _enqueue, ":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "later"}]},
        recipe_hash="capacity-deferred-no-poll",
    )

    results = dispatch_job_batch(backend, [job])

    assert isinstance(results[0], JobHandle)
    assert results[0].deferred_request is not None
    assert calls == {"enqueue": 1, "poll": 0}


def test_dispatch_job_batch_chunks_large_batch_over_one_thousand():
    """Batches exceeding ENQUEUE_BATCH_MAX (1000) are partitioned across multiple calls."""
    storage = MockStorage()
    enqueue_batch_sizes = []

    def _enqueue(url, json=None, **_kw):
        jobs = json.get("jobs", [])
        enqueue_batch_sizes.append(len(jobs))
        return _accept_all(url, json=json)

    mock_session = MagicMock()
    mock_session.post.side_effect = _router({":enqueue-batch": _enqueue})

    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://dispatch-v2.example.com"
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)

    jobs = [
        InferenceJob(
            task="tag",
            inputs={"messages": [{"role": "user", "content": f"job {i}"}]},
            recipe_hash=f"recipe-chunk-{i}",
        )
        for i in range(1050)
    ]

    results = dispatch_job_batch(backend, jobs)

    assert len(results) == 1050
    assert enqueue_batch_sizes == [1000, 50]
    assert all(isinstance(r, JobHandle) for r in results)


def test_poll_batch_acks_only_validated_successes_in_one_batched_call():
    """review/44 "Consumption ack": once a result is durably in the deferred registry the
    coordinator may retire that job immediately rather than holding it for
    COMPLETED_RETENTION_DAYS. The ack must be one call per poll chunk (not per job), and must
    cover ONLY jobs whose result was fetched, validated and persisted -- a job whose structured
    output failed validation is exactly what the sweep's schema-correction path re-reads, so
    acking it would delete the row out from under that recovery."""
    storage = MockStorage()
    ack_calls = []

    storage.put_cas(
        "results/good.json",
        json.dumps({"choices": [{"message": {"content": '{"pong": true}'}}]}).encode("utf-8"),
        "application/json",
    )
    storage.put_cas(
        "results/bad.json",
        json.dumps({"choices": [{"message": {"content": "not json at all"}}]}).encode("utf-8"),
        "application/json",
    )

    def _poll(_url, json=None, **_kw):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {"id": "good", "state": "completed", "result_key": "results/good.json"},
                    {"id": "bad", "state": "completed", "result_key": "results/bad.json"},
                    {"id": "failed", "state": "failed", "error": "job_failed"},
                    {"id": "pending", "state": "queued"},
                ]
            },
        )

    def _ack(_url, json=None, **_kw):
        ack_calls.append(json["ids"])
        return _mock_response(status_code=200, json_data={"acked": json["ids"], "ignored": []})

    session = MagicMock()
    session.post.side_effect = _router({":poll-batch": _poll, ":ack-batch": _ack})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handles = [
        JobHandle(task="tag", recipe_hash="r-good", backend="llm-dispatch-v2", ref="good"),
        JobHandle(
            task="tag",
            recipe_hash="r-bad",
            backend="llm-dispatch-v2",
            ref="bad",
            structured_output="dispatch-v2-test-pong",
        ),
        JobHandle(task="tag", recipe_hash="r-failed", backend="llm-dispatch-v2", ref="failed"),
        JobHandle(task="tag", recipe_hash="r-pending", backend="llm-dispatch-v2", ref="pending"),
    ]

    results = backend.poll_batch(handles)

    assert ack_calls == [["good"]], (
        f"exactly one batched ack containing only the validated success; got {ack_calls}"
    )
    assert isinstance(results["good"], JobResult)
    assert isinstance(results["bad"], LLMStructuredOutputError)
    assert isinstance(results["failed"], LLMDispatchTerminalError)
    assert results["pending"] is None


def test_poll_batch_ack_failure_never_fails_an_otherwise_successful_poll():
    """The result is already durable client-side before the ack is attempted, so a failed ack
    costs nothing but a later purge -- it must not turn a good poll into an error."""
    storage = MockStorage()
    storage.put_cas(
        "results/j1.json",
        json.dumps({"choices": [{"message": {"content": "done"}}]}).encode("utf-8"),
        "application/json",
    )

    def _poll(_url, json=None, **_kw):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [{"id": "j1", "state": "completed", "result_key": "results/j1.json"}]
            },
        )

    def _ack(_url, json=None, **_kw):
        raise requests.RequestException("coordinator unreachable")

    session = MagicMock()
    session.post.side_effect = _router({":poll-batch": _poll, ":ack-batch": _ack})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handle = JobHandle(task="tag", recipe_hash="r1", backend="llm-dispatch-v2", ref="j1")

    results = backend.poll_batch([handle])
    assert isinstance(results["j1"], JobResult)


def test_poll_batch_resolves_completed_results_concurrently():
    """Each completed job costs several sequential B2 round trips, and they are pure I/O wait --
    resolving them serially made the daily sweep's runtime scale with the completion count. A
    threading.Barrier is a deterministic check: it can only be cleared if two handles are in
    get_bytes at the same time, so a regression back to a serial loop times out here."""
    barrier = threading.Barrier(2, timeout=5)
    storage = MockStorage()
    for ref in ("a", "b"):
        storage.put_cas(
            f"results/{ref}.json",
            json.dumps({"choices": [{"message": {"content": ref}}]}).encode("utf-8"),
            "application/json",
        )

    real_get_bytes = storage.get_bytes

    def _blocking_get_bytes(key):
        if key.startswith("results/"):
            barrier.wait()  # raises BrokenBarrierError on timeout if resolution is serial
        return real_get_bytes(key)

    storage.get_bytes = _blocking_get_bytes

    def _poll(_url, json=None, **_kw):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {"id": "a", "state": "completed", "result_key": "results/a.json"},
                    {"id": "b", "state": "completed", "result_key": "results/b.json"},
                ]
            },
        )

    session = MagicMock()
    session.post.side_effect = _router({":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handles = [
        JobHandle(task="tag", recipe_hash=f"r-{ref}", backend="llm-dispatch-v2", ref=ref)
        for ref in ("a", "b")
    ]

    results = backend.poll_batch(handles)
    assert isinstance(results["a"], JobResult)
    assert isinstance(results["b"], JobResult)


def test_poll_batch_one_malformed_result_does_not_lose_a_valid_sibling():
    """A result body that isn't valid UTF-8/JSON must fail only its own job. Before this fix,
    _resolve_completed's except clause only caught LLMBackendError, so an uncaught
    JSONDecodeError inside list(pool.map(...)) would propagate and abort merging results for
    every handle in the batch -- not just the malformed one."""
    storage = MockStorage()
    storage.put_cas(
        "results/good.json",
        json.dumps({"choices": [{"message": {"content": "fine"}}]}).encode("utf-8"),
        "application/json",
    )
    # Not valid UTF-8: an isolated continuation byte.
    storage.put_cas("results/bad.json", b"\xff\xfe not json", "application/json")

    def _poll(_url, json=None, **_kw):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {"id": "good", "state": "completed", "result_key": "results/good.json"},
                    {"id": "bad", "state": "completed", "result_key": "results/bad.json"},
                ]
            },
        )

    session = MagicMock()
    session.post.side_effect = _router({":poll-batch": _poll})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handles = [
        JobHandle(task="tag", recipe_hash="r-good", backend="llm-dispatch-v2", ref="good"),
        JobHandle(task="tag", recipe_hash="r-bad", backend="llm-dispatch-v2", ref="bad"),
    ]

    results = backend.poll_batch(handles)

    # The malformed job is reported as its own failure...
    assert isinstance(results["bad"], LLMBackendError)
    assert "bad" in str(results["bad"])
    # ...but the good sibling's result is resolved and persisted, not lost.
    assert isinstance(results["good"], JobResult)
    from citypods.compute.llm_deferred import look_up_deferred

    stored = look_up_deferred(storage, "r-good")
    assert isinstance(stored, JobResult)


def test_poll_batch_retires_consumed_jobs_after_deleting_their_b2_objects():
    """Tier 3: a completed result that is durably persisted has its payload/result objects deleted
    client-side and its row retired; retired jobs are not also acked, a job the Worker declines
    (e.g. superseded after our poll) falls back to the plain ack, and nothing is deleted for a
    result that failed validation or a job that is not completed."""
    storage = MockStorage()
    for ref in ("a", "b", "bad"):
        content = '{"pong": true}' if ref != "bad" else "not json"
        storage.put_cas(
            f"results/{ref}.json",
            json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8"),
            "application/json",
        )
        storage.put_cas(f"payloads/{ref}/request.json", b"{}", "application/json")
    storage.put_cas("payloads/pending/request.json", b"{}", "application/json")

    def _poll(_url, json=None, **_kw):
        return _mock_response(
            status_code=200,
            json_data={
                "statuses": [
                    {
                        "id": ref,
                        "state": "completed",
                        "result_key": f"results/{ref}.json",
                        "payload_key": f"payloads/{ref}/request.json",
                    }
                    for ref in ("a", "b", "bad")
                ]
                + [{"id": "pending", "state": "queued", "payload_key": None}]
            },
        )

    retire_calls, ack_calls = [], []

    def _retire(_url, json=None, **_kw):
        retire_calls.append(json["items"])
        # "b" was superseded after our poll: the Worker declines it.
        return _mock_response(status_code=200, json_data={"retired": ["a"], "ignored": ["b"]})

    def _ack(_url, json=None, **_kw):
        ack_calls.append(json["ids"])
        return _mock_response(status_code=200, json_data={"acked": json["ids"], "ignored": []})

    session = MagicMock()
    session.post.side_effect = _router(
        {":poll-batch": _poll, ":retire-batch": _retire, ":ack-batch": _ack}
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handles = [
        JobHandle(task="tag", recipe_hash=f"r-{ref}", backend="llm-dispatch-v2", ref=ref)
        for ref in ("a", "b")
    ] + [
        JobHandle(
            task="tag",
            recipe_hash="r-bad",
            backend="llm-dispatch-v2",
            ref="bad",
            structured_output="dispatch-v2-test-pong",
        ),
        JobHandle(task="tag", recipe_hash="r-pending", backend="llm-dispatch-v2", ref="pending"),
    ]

    results = backend.poll_batch(handles)

    assert isinstance(results["a"], JobResult) and isinstance(results["b"], JobResult)
    assert sorted(item["id"] for item in retire_calls[0]) == ["a", "b"]
    assert {item["id"]: item["result_key"] for item in retire_calls[0]}["a"] == "results/a.json"
    assert ack_calls == [["b"]], "only the declined job falls back to the plain ack"
    for ref in ("a", "b"):
        assert storage.get_bytes(f"results/{ref}.json") is None
        assert storage.get_bytes(f"payloads/{ref}/request.json") is None
    # Never deleted: a result that failed validation (schema correction re-reads it) and a job
    # that is not completed.
    assert storage.get_bytes("results/bad.json") is not None
    assert storage.get_bytes("payloads/bad/request.json") is not None
    assert storage.get_bytes("payloads/pending/request.json") is not None


def test_failed_job_retired_only_after_marker_persisted():
    """P6: a failed job's payload and row go only after the sweep's failure marker is durable."""
    from citypods.compute.llm import LLMDispatchTerminalError

    storage = MockStorage()
    storage.put_cas("payloads/f/request.json", b"{}", "application/json")
    calls = []

    def _retire(_url, json=None, **_kw):
        calls.append(json["items"])
        return _mock_response(status_code=200, json_data={"retired": ["f"], "ignored": []})

    session = MagicMock()
    session.post.side_effect = _router({":retire-batch": _retire})
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    handle = JobHandle(task="tag", recipe_hash="r-f", backend="llm-dispatch-v2", ref="f")
    error = LLMDispatchTerminalError("failed", payload_key="payloads/f/request.json")

    assert backend.retire_failed_dispatched(storage, handle, error) is False
    assert calls == [] and storage.get_bytes("payloads/f/request.json") is not None

    error.marker_persisted = True
    assert backend.retire_failed_dispatched(storage, handle, error) is True
    assert calls == [[{"id": "f", "state": "failed", "payload_key": "payloads/f/request.json"}]]
    assert storage.get_bytes("payloads/f/request.json") is None

    # An older Worker reports no payload key for a failed job: nothing is deleted or retired.
    legacy = LLMDispatchTerminalError("failed")
    legacy.marker_persisted = True
    assert backend.retire_failed_dispatched(storage, handle, legacy) is False
    assert len(calls) == 1


def test_client_retire_can_be_disabled():
    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
        dispatch_v2_client_retire=False,
    )
    backend = LiteLLMBackend(config, http_session=MagicMock(), storage=MockStorage())
    assert backend._retire_consumed(MockStorage(), [("a", "results/a.json", None)]) == set()


@pytest.mark.parametrize(
    "body",
    [["a"], "a", None, {"retired": "a"}, {"retired": ["a", "not-sent", 7]}],
)
def test_retire_tolerates_malformed_responses(body):
    """A malformed retire-batch body never raises out of the poll, and only refs this call sent
    can count as retired; anything else falls back to the plain ack."""
    storage = MockStorage()
    storage.put_cas("results/a.json", b"{}", "application/json")
    session = MagicMock()
    session.post.return_value = _mock_response(status_code=200, json_data=body)
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    retired = backend._retire_consumed(storage, [("a", "results/a.json", None)])
    well_formed = isinstance(body, dict) and isinstance(body["retired"], list)
    assert retired == ({"a"} if well_formed else set())


@pytest.mark.parametrize("reason", ["daily_row_budget", "queue_full"])
def test_enqueue_batch_defers_and_closes_ingress_on_row_budget_or_full_queue(reason):
    """The Worker's daily row threshold and pending-queue cap defer work (retry after the reset)
    and close ingress for the rest of the process, like the daily job cap."""
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = lambda url, json=None, **_kw: _mock_response(
        status_code=200,
        json_data={
            "accepted": [],
            "rejected": [{"id": job["id"], "reason": reason} for job in json["jobs"]],
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag", inputs={"messages": [{"role": "user", "content": "later"}]}, recipe_hash="rb"
    )
    result = backend.enqueue_batch([job])
    assert isinstance(result[0], JobHandle)
    assert result[0].ref.startswith(f"deferred-{reason}-")
    assert backend._daily_ingest_exhausted is True


def test_dispatch_v2_ingress_status_encodes_purpose_and_validates_shape():
    session = MagicMock()
    session.get.return_value = _mock_response(
        status_code=200, json_data={"open": False, "reasons": ["daily_row_budget"]}
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
            dispatch_v2_auth_token="tok",
        ),
        http_session=session,
    )
    status = backend.dispatch_v2_ingress_status("topic-tags:tagger")
    assert status["open"] is False
    url = session.get.call_args.args[0]
    assert url == "https://dispatch-v2.example.com/v2/ingress-status?purpose=topic-tags%3Atagger"
    assert session.get.call_args.kwargs["headers"]["authorization"] == "Bearer tok"

    session.get.return_value = _mock_response(status_code=200, json_data={"reasons": []})
    with pytest.raises(LLMBackendError):
        backend.dispatch_v2_ingress_status("topic-tags:tagger")


def test_dispatch_v2_calibration_encodes_route_and_validates_shape():
    session = MagicMock()
    session.get.return_value = _mock_response(
        status_code=200,
        json_data={"route_id": "gemma_4_31b_primary", "input_ratio_effective": 1.56},
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
            dispatch_v2_auth_token="tok",
        ),
        http_session=session,
    )
    assert backend.dispatch_v2_calibration("gemma_4_31b_primary", "tag")[
        "input_ratio_effective"
    ] == pytest.approx(1.56)
    assert session.get.call_args.args[0] == (
        "https://dispatch-v2.example.com/v2/calibration"
        "?route_id=gemma_4_31b_primary&prompt_family=tag"
    )
    assert session.get.call_args.kwargs["headers"]["authorization"] == "Bearer tok"

    session.get.return_value = _mock_response(status_code=200, json_data={"route_id": "x"})
    with pytest.raises(LLMBackendError):
        backend.dispatch_v2_calibration("gemma_4_31b_primary", "tag")


def test_dispatch_v2_learned_input_ratio_caches_and_fails_open(monkeypatch):
    from citypods.compute import llm

    monkeypatch.setattr(llm, "_V2_LEARNED_INPUT_RATIOS", {})
    session = MagicMock()
    session.get.return_value = _mock_response(
        status_code=200, json_data={"input_ratio_effective": 1.56}
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
    )
    assert llm.dispatch_v2_learned_input_ratio("r1", "tag", backend=backend) == pytest.approx(1.56)
    assert llm.dispatch_v2_learned_input_ratio("r1", "tag", backend=backend) == pytest.approx(1.56)
    assert session.get.call_count == 1

    # A broken Worker leaves sizing on the catalog prior, and is not retried within the run.
    session.get.return_value = _mock_response(status_code=503, json_data={})
    assert llm.dispatch_v2_learned_input_ratio("r2", "tag", backend=backend) is None
    assert llm.dispatch_v2_learned_input_ratio("r2", "tag", backend=backend) is None
    assert session.get.call_count == 2

    no_v2 = LiteLLMBackend(
        LLMBackendConfig(model="gemini/gemini-3-flash-preview"), http_session=MagicMock()
    )
    assert llm.dispatch_v2_learned_input_ratio("r3", "tag", backend=no_v2) is None


def test_dispatch_v2_ingress_open_reports_closed_and_fails_closed_if_unavailable():
    from citypods.compute.llm import dispatch_v2_ingress_open

    session = MagicMock()
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
    )
    session.get.return_value = _mock_response(
        status_code=200, json_data={"open": False, "reasons": ["queue_full"]}
    )
    is_open, status = dispatch_v2_ingress_open("chapter-agenda", backend=backend)
    assert is_open is False and status["reasons"] == ["queue_full"]

    # A configured but unreachable Worker closes only this lane until preflight recovers.
    session.get.return_value = _mock_response(status_code=503, json_data={})
    is_open, status = dispatch_v2_ingress_open("chapter-agenda", backend=backend)
    assert is_open is False
    assert status == {
        "open": False,
        "purpose": "chapter-agenda",
        "reasons": ["preflight_unavailable"],
    }

    no_v2 = LiteLLMBackend(
        LLMBackendConfig(model="gemini/gemini-3-flash-preview"), http_session=MagicMock()
    )
    assert dispatch_v2_ingress_open("chapter-agenda", backend=no_v2) == (True, None)


def test_dispatch_mode_requires_the_v2_worker_url():
    with pytest.raises(ValueError, match="dispatch mode requires LLM_DISPATCH_V2_URL"):
        LiteLLMBackend(
            LLMBackendConfig(model="gemini/gemini-3-flash-preview", mode="dispatch"),
            http_session=MagicMock(),
        )


def _dispatch_mode_backend(monkeypatch):
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            mode="dispatch",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=MagicMock(),
        storage=MockStorage(),
        completion=lambda **_kwargs: pytest.fail("dispatch mode called a provider directly"),
    )
    enqueued = []

    def fake_enqueue(jobs):
        enqueued.extend(jobs)
        return [
            JobHandle(task=j.task, recipe_hash=j.recipe_hash, backend="llm-dispatch-v2", ref="j1")
            for j in jobs
        ]

    monkeypatch.setattr(backend, "enqueue_batch", fake_enqueue)
    return backend, enqueued


def test_dispatch_mode_policy_job_goes_to_the_v2_worker(monkeypatch):
    backend, enqueued = _dispatch_mode_backend(monkeypatch)
    job = InferenceJob(
        task="summarize",
        recipe_hash="recipe-dispatch",
        inputs={
            "content": "hello",
            "llm_policy": LLMRequestPolicy(allowed_models=("gemini/gemini-3-flash-preview",)),
        },
    )
    result = backend.run_inference(job)
    assert isinstance(result, JobHandle) and result.backend == "llm-dispatch-v2"
    assert [j.recipe_hash for j in enqueued] == ["recipe-dispatch"]


def test_dispatch_mode_job_without_a_policy_goes_to_the_v2_worker(monkeypatch):
    backend, enqueued = _dispatch_mode_backend(monkeypatch)
    job = InferenceJob(task="summarize", recipe_hash="recipe-plain", inputs={"content": "hello"})
    result = backend.run_inference(job)
    assert isinstance(result, JobHandle) and result.backend == "llm-dispatch-v2"
    assert [j.recipe_hash for j in enqueued] == ["recipe-plain"]


def test_a_retired_v1_worker_handle_is_terminal_and_not_schema_corrected():
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=MagicMock(),
    )
    legacy = JobHandle(
        task="tag", recipe_hash="recipe-v1", backend=backend.name, ref="/v1/requests/chatcmpl-1"
    )
    with pytest.raises(LLMDispatchTerminalError, match="retired v1 dispatch Worker"):
        backend.reconcile(legacy)
    with pytest.raises(LLMBackendError, match="not supported"):
        backend.retry_malformed_dispatched(legacy)


def test_queue_input_estimate_includes_response_schema():
    import math

    from citypods.compute.llm_policy import estimate_tokens

    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
            dispatch_v2_auth_token="secret-v2",
        ),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        inputs={
            "messages": [{"role": "user", "content": "hello"}],
            "structured_output": "dispatch-v2-test-pong",
        },
    )
    backend.enqueue_batch([job])
    payload_key = next(key for key in storage.files if key.startswith("payloads/"))
    payload = json.loads(storage.files[payload_key])
    submitted = session.post.call_args.kwargs["json"]["jobs"][0]
    assert submitted["input_token_estimate"] == (
        estimate_tokens(payload["messages"])
        + math.ceil(len(json.dumps(payload["structured_output"])) / 4)
    )
    context = backend._structural_recovery_context(job)
    assert context["input_estimate"] == submitted["input_token_estimate"]
    assert context["input_identity"] == submitted["request_digest"]


def test_structural_recovery_context_tracks_only_the_pinned_physical_route():
    route_id = "beatapi_deepseek_v4_1_flash_free"
    request = InferenceJob(
        task="tag",
        recipe_hash="p3-pinned-route",
        inputs={
            "messages": [{"role": "user", "content": "evidence"}],
            "llm_policy": LLMRequestPolicy(
                allowed_models=("deepseek/deepseek-v4.1-flash",),
                allowed_route_ids=(route_id,),
                queue_only=True,
            ),
        },
    )
    backend = LiteLLMBackend(LLMBackendConfig())

    context = backend._structural_recovery_context(request)

    assert context["allowed_route_ids"] == [route_id]
    assert set(context["route_generations"]) == {route_id}


def test_structural_generation_retry_uses_new_idempotency_and_cannot_loop(monkeypatch):
    from dataclasses import replace

    from citypods.compute import llm_deferred
    from citypods.compute.llm_deferred import (
        discard_terminal_failure,
        snapshot_deferred_handles,
    )
    from citypods.compute.llm_policy import ROUTES

    model = "gemini/gemini-3.1-flash-lite"
    old_route = replace(ROUTES[model], route_id="old-route")
    monkeypatch.setattr(llm_deferred, "ROUTE_CANDIDATES", {model: (old_route,)})
    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(model=model, dispatch_v2_url="https://dispatch-v2.example.com"),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        recipe_hash="structural-recipe",
        inputs={
            "messages": [{"role": "user", "content": "classify a short meeting"}],
            "llm_policy": LLMRequestPolicy(allowed_models=(model,), queue_only=True),
            "max_tokens": 100,
        },
    )
    first = backend.enqueue_batch([job])[0]
    assert isinstance(first, JobHandle)
    error = LLMDispatchTerminalError(
        "retired", terminal_reason="route_retired", terminal_catalog_digest="same-worker-catalog"
    )
    discard_terminal_failure(
        storage, snapshot_deferred_handles(storage, [first]), first, error, structural=True
    )
    assert isinstance(backend.enqueue_batch([job])[0], LLMBackendError)
    assert session.post.call_count == 1
    new_route = replace(old_route, route_id="new-route")
    monkeypatch.setattr(llm_deferred, "ROUTE_CANDIDATES", {model: (new_route,)})
    second = backend.enqueue_batch([job])[0]
    assert isinstance(second, JobHandle)
    assert second.ref != first.ref
    sent = session.post.call_args.kwargs["json"]["jobs"][0]
    assert ":recovery:" in sent["idempotency_key"]
    # Even if the deployed Worker still reports the old digest, this local generation gets
    # only one fresh submission; the next terminal audit captures it and closes the loop.
    discard_terminal_failure(
        storage, snapshot_deferred_handles(storage, [second]), second, error, structural=True
    )
    assert isinstance(backend.enqueue_batch([job])[0], LLMBackendError)
    assert session.post.call_count == 2


def test_enqueue_builds_each_recovery_context_once_and_reads_marker_once():
    from citypods.compute.llm_deferred import deferred_failure_key

    class CountingStorage(MockStorage):
        def __init__(self):
            super().__init__()
            self.marker_reads = 0

        def get_file(self, key, local_path):
            if key.startswith("state/llm_deferred_failures/"):
                self.marker_reads += 1
            return super().get_file(key, local_path)

    storage = CountingStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://dispatch-v2.example.com"
        ),
        http_session=session,
        storage=storage,
    )
    backend._structural_recovery_context = MagicMock(wraps=backend._structural_recovery_context)
    jobs = [
        InferenceJob(
            task="tag",
            recipe_hash=f"ordinary-{i}",
            inputs={
                "messages": [{"role": "user", "content": "hi"}],
                "structured_output": "dispatch-v2-test-pong",
            },
        )
        for i in range(3)
    ]
    assert all(isinstance(result, JobHandle) for result in backend.enqueue_batch(jobs))
    assert backend._structural_recovery_context.call_count == 3
    assert storage.marker_reads == 3
    # A structurally blocked lineage with a new fitting generation also reuses the one read.
    recovery_job = InferenceJob(
        task="tag",
        recipe_hash="new-generation",
        inputs={"messages": [{"role": "user", "content": "hi"}]},
    )
    storage.files[deferred_failure_key(recovery_job.recipe_hash)] = json.dumps(
        {
            "status": "structural_blocked",
            "failure_count": 0,
            "recovery_context": {"route_generations": {}},
        }
    ).encode()
    assert isinstance(backend.enqueue_batch([recovery_job])[0], JobHandle)
    assert backend._structural_recovery_context.call_count == 4
    assert storage.marker_reads == 4
    assert ":recovery:" in session.post.call_args.kwargs["json"]["jobs"][0]["idempotency_key"]


def test_recovery_context_is_bound_to_the_accepted_duplicate_payload():
    from citypods.compute.llm_deferred import deferred_key

    storage = MockStorage()
    session = MagicMock()

    def accept_first(url, json=None, **kwargs):
        first, second = json["jobs"]
        return _mock_response(
            status_code=200,
            json_data={
                "accepted": [{"id": first["id"], "submitted_id": first["id"]}],
                "rejected": [{"id": second["id"], "reason": "idempotency_conflict"}],
            },
        )

    session.post.side_effect = accept_first
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview", dispatch_v2_url="https://dispatch-v2.example.com"
        ),
        http_session=session,
        storage=storage,
    )
    jobs = [
        InferenceJob(
            task="tag",
            recipe_hash="duplicate-recipe",
            inputs={"messages": [{"role": "user", "content": content}]},
        )
        for content in ("original accepted input", "conflicting replacement")
    ]
    accepted, rejected = backend.enqueue_batch(jobs)
    assert isinstance(accepted, JobHandle)
    assert isinstance(rejected, LLMBackendError)
    record = json.loads(storage.files[deferred_key("duplicate-recipe")])
    submitted = session.post.call_args.kwargs["json"]["jobs"][0]
    assert record["recovery_context"]["input_identity"] == submitted["request_digest"]


@pytest.mark.parametrize("explicit_missing", [True, False])
def test_poll_batch_requires_explicit_missing_proof(explicit_missing, tmp_path, monkeypatch):
    from citypods.compute.llm import LLMDispatchMissingError, _LLMBatchItemError
    from citypods.compute.llm_submission_telemetry import TELEMETRY_FILE_ENV

    telemetry = tmp_path / "telemetry.jsonl"
    monkeypatch.setenv(TELEMETRY_FILE_ENV, str(telemetry))
    storage = MockStorage()
    session = MagicMock()
    body = {"statuses": []}
    if explicit_missing:
        body["missing"] = ["gone"]
    session.post.return_value = _mock_response(json_data=body)
    backend = LiteLLMBackend(
        LLMBackendConfig(dispatch_v2_url="https://dispatch.example"),
        storage=storage,
        http_session=session,
    )
    handle = JobHandle(task="tag", recipe_hash="r", ref="gone", backend="llm-dispatch-v2")
    result = backend.poll_batch([handle])["gone"]
    assert isinstance(result, LLMDispatchMissingError if explicit_missing else _LLMBatchItemError)
    # Observing absence must not enqueue, cancel or spend a provider retry.
    assert session.post.call_count == 1
    assert not storage.files
    events = [json.loads(line) for line in telemetry.read_text().splitlines()]
    task_event = next(event for event in events if event["event"] == "llm_pending_poll")
    assert task_event["task"] == "tag"
    assert task_event["missing" if explicit_missing else "unknown"] == 1
    assert "gone" not in telemetry.read_text()


def test_poll_missing_job_preserves_a_concurrently_persisted_result():
    from citypods.compute.llm_deferred import write_deferred

    storage = MockStorage()
    done = JobResult(task="tag", recipe_hash="r", output={"answer": "already consumed"})
    write_deferred(storage, "r", done)
    session = MagicMock()
    session.post.return_value = _mock_response(json_data={"statuses": [], "missing": ["gone"]})
    backend = LiteLLMBackend(
        LLMBackendConfig(dispatch_v2_url="https://dispatch.example"),
        storage=storage,
        http_session=session,
    )
    handle = JobHandle(task="tag", recipe_hash="r", ref="gone", backend="llm-dispatch-v2")
    assert backend.poll_batch([handle])["gone"] == done


@pytest.mark.parametrize(
    "body",
    [
        {"statuses": [], "missing": "gone"},
        {"statuses": [], "missing": [17]},
        {"statuses": [], "missing": ["not-requested"]},
        {"statuses": [{"id": "gone", "state": "queued"}], "missing": ["gone"]},
    ],
)
def test_poll_batch_rejects_invalid_absence_proofs(body):
    from citypods.compute.llm import _LLMBatchItemError

    storage = MockStorage()
    session = MagicMock()
    session.post.return_value = _mock_response(json_data=body)
    backend = LiteLLMBackend(
        LLMBackendConfig(dispatch_v2_url="https://dispatch.example"),
        storage=storage,
        http_session=session,
    )
    handle = JobHandle(task="tag", recipe_hash="r", ref="gone", backend="llm-dispatch-v2")
    assert isinstance(backend.poll_batch([handle])["gone"], _LLMBatchItemError)
    assert not storage.files


@pytest.mark.parametrize("refusal", ["http429", "purpose_write_budget_exceeded"])
def test_quota_deferral_preserves_structured_contract_through_sweep(refusal):
    from citypods.compute.llm_deferred import look_up_deferred
    from scripts.llm_deferred_sweep import _job_from_deferred_handle

    storage = MockStorage()
    session = MagicMock()

    def post(url, json=None, **kwargs):
        if refusal == "http429":
            return _mock_response(status_code=429)
        return _mock_response(
            json_data={
                "accepted": [],
                "rejected": [{"id": row["id"], "reason": refusal} for row in json["jobs"]],
            }
        )

    session.post.side_effect = post
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        storage=storage,
        http_session=session,
    )
    job = InferenceJob(
        task="tag",
        recipe_hash="schema-deferral",
        inputs={
            "messages": [{"role": "user", "content": "hello"}],
            "structured_output": "dispatch-v2-test-pong",
            "llm_policy": LLMRequestPolicy(
                allowed_models=("gemini/gemini-3-flash-preview",),
                queue_only=True,
                purpose="r6-moments",
            ),
        },
    )
    handle = backend.enqueue_batch([job])[0]
    assert handle.structured_output == "dispatch-v2-test-pong"
    write_deferred(storage, job.recipe_hash, handle)
    restored = look_up_deferred(storage, job.recipe_hash)
    rebuilt = _job_from_deferred_handle(restored)
    assert rebuilt.inputs["structured_output"] == "dispatch-v2-test-pong"


def test_refusal_persist_sweep_submit_preserves_output_mode_and_backup_routes():
    from datetime import UTC, datetime, timedelta

    from citypods.compute.llm_deferred import look_up_deferred
    from scripts.llm_deferred_sweep import _job_from_deferred_handle, _with_sweep_deadline

    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = lambda url, json=None, **kwargs: _mock_response(
        json_data={
            "accepted": [],
            "rejected": [
                {"id": row["id"], "reason": "purpose_write_budget_exceeded"} for row in json["jobs"]
            ],
        }
    )
    config = LLMBackendConfig(
        model="gemini/gemini-3.5-flash-lite", dispatch_v2_url="https://dispatch-v2.example.com"
    )
    backend = LiteLLMBackend(config, storage=storage, http_session=session)
    policy = LLMRequestPolicy(
        allowed_models=("gemini/gemini-3.5-flash-lite",),
        backup_models=("zai/glm-5.3-flash",),
        backup_after_attempts=2,
        priority=0,
        purpose="r6-moments",
        queue_only=True,
    )
    job = InferenceJob(
        task="moment-extraction",
        recipe_hash="fidelity",
        inputs={
            "messages": [{"role": "user", "content": "meeting"}],
            "max_tokens": 36864,
            "max_tokens_mode": "route_max",
            "timeout": 720,
            "structured_output": "dispatch-v2-test-pong",
            "llm_policy": policy,
        },
    )
    backend.enqueue_batch([job])
    restored = look_up_deferred(storage, job.recipe_hash)
    updated = _with_sweep_deadline(restored, datetime.now(UTC) + timedelta(minutes=90))
    rebuilt = _job_from_deferred_handle(updated)
    # A new sweep backend is not carrying the prior process's purpose-closed cache.
    session.post.side_effect = _accept_all
    fresh = LiteLLMBackend(config, storage=storage, http_session=session)
    assert isinstance(fresh.enqueue_batch([rebuilt])[0], JobHandle)
    request = session.post.call_args.kwargs["json"]["jobs"][0]
    sent_policy = json.loads(request["policy_json"])
    assert sent_policy["backup_models"] == ["zai/glm-5.3-flash"]
    assert sent_policy["backup_after_attempts"] == 2
    assert request["priority"] == 0
    assert request["max_output_token_estimate"] == 36864
    payload = json.loads(storage.files[request["payload_key"]])
    assert payload["max_tokens_mode"] == "route_max"
    assert rebuilt.inputs["timeout"] == 720
    assert rebuilt.inputs["structured_output"] == "dispatch-v2-test-pong"


def test_singleton_reconciliation_holds_legacy_unsubmitted_moments():
    from citypods.compute.llm_policy import DeferredLLMRequest

    session = MagicMock()
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3.5-flash-lite", dispatch_v2_url="https://dispatch-v2.example.com"
        ),
        storage=MockStorage(),
        http_session=session,
    )
    legacy = JobHandle(
        task="moment-extraction",
        recipe_hash="old-capsule",
        backend="llm-dispatch-v2",
        ref="deferred:old",
        deferred_request=DeferredLLMRequest(
            messages=(), policy=LLMRequestPolicy(), metadata_version=0
        ),
    )
    assert backend.reconcile(legacy) is None
    session.post.assert_not_called()


def test_terminal_retry_uses_new_stable_idempotency_generation():
    from citypods.compute.llm_deferred import discard_terminal_failure, snapshot_deferred_handles

    storage = MockStorage()
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(model="gemini/gemini-3.5-flash-lite", dispatch_v2_url="https://worker"),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        recipe_hash="retry-generation",
        inputs={
            "messages": [{"role": "user", "content": "classify"}],
            "llm_policy": LLMRequestPolicy(
                allowed_models=("gemini/gemini-3.5-flash-lite",), queue_only=True
            ),
        },
    )
    first = backend.enqueue_batch([job])[0]
    first_key = session.post.call_args.kwargs["json"]["jobs"][0]["idempotency_key"]
    discard_terminal_failure(
        storage,
        snapshot_deferred_handles(storage, [first]),
        first,
        LLMDispatchTerminalError("failed"),
    )
    second = backend.enqueue_batch([job])[0]
    second_key = session.post.call_args.kwargs["json"]["jobs"][0]["idempotency_key"]
    assert second.ref != first.ref
    assert second_key != first_key
    assert second_key.endswith(":recovery:terminal-1")
    backend.enqueue_batch([job])
    assert session.post.call_args.kwargs["json"]["jobs"][0]["idempotency_key"] == second_key


def test_reset_generation_survives_failure_and_does_not_reuse_old_job_key():
    from citypods.compute.llm_deferred import (
        _read_json,
        _write_json,
        deferred_failure_key,
        discard_terminal_failure,
        snapshot_deferred_handles,
    )

    storage = MockStorage()
    generation = "a" * 32
    marker = {
        "task": "tag",
        "status": "retryable",
        "failure_count": 0,
        "retry_generation": generation,
    }
    _write_json(storage, deferred_failure_key("reset-test"), json.dumps(marker).encode())
    session = MagicMock()
    session.post.side_effect = _accept_all
    backend = LiteLLMBackend(
        LLMBackendConfig(model="gemini/gemini-3.5-flash-lite", dispatch_v2_url="https://worker"),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="tag",
        recipe_hash="reset-test",
        inputs={
            "messages": [{"role": "user", "content": "classify"}],
            "llm_policy": LLMRequestPolicy(
                allowed_models=("gemini/gemini-3.5-flash-lite",), queue_only=True
            ),
        },
    )
    first = backend.enqueue_batch([job])[0]
    key = session.post.call_args.kwargs["json"]["jobs"][0]["idempotency_key"]
    assert key.endswith(f":recovery:reset-{generation}-terminal-0")
    discard_terminal_failure(
        storage, snapshot_deferred_handles(storage, [first]), first, LLMDispatchTerminalError("bad")
    )
    assert _read_json(storage, deferred_failure_key("reset-test"))["retry_generation"] == generation
    second = backend.enqueue_batch([job])[0]
    key = session.post.call_args.kwargs["json"]["jobs"][0]["idempotency_key"]
    assert key.endswith(f":recovery:reset-{generation}-terminal-1")

    from dataclasses import replace

    from citypods.compute.llm_deferred import record_schema_correction, write_deferred

    corrected = replace(second, ref="corrected-job")
    write_deferred(storage, job.recipe_hash, corrected)
    record_schema_correction(storage, corrected, RuntimeError("invalid schema"))
    session.post.reset_mock()
    assert backend.enqueue_batch([job])[0] == corrected
    session.post.assert_not_called()

    from citypods.compute.llm_deferred import deferred_key

    storage.delete(deferred_key(job.recipe_hash))
    assert isinstance(backend.enqueue_batch([job])[0], LLMBackendError)
    session.post.assert_not_called()


def test_enqueue_batch_marks_tokenizer_counts_source_when_counted(monkeypatch):
    """Review/69: counted jobs carry input_token_count_source=tokenizer-v1 next to
    input_tokens_by_model; uncounted jobs carry neither."""
    from citypods.compute import llm as llm_module

    submitted: dict = {}

    def _capture(url, json=None, headers=None, timeout=None):
        submitted.update(json or {})
        return _accept_all(url, json=json, headers=headers, timeout=timeout)

    storage = MockStorage()
    mock_session = MagicMock()
    mock_session.post.side_effect = _capture
    config = LLMBackendConfig(
        model="gemini/gemini-3-flash-preview",
        dispatch_v2_url="https://dispatch-v2.example.com",
        dispatch_v2_auth_token="secret-v2",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)
    job = InferenceJob(
        task="tag",
        inputs={"messages": [{"role": "user", "content": "hello"}]},
        recipe_hash="recipe-counted",
    )
    monkeypatch.setattr(
        llm_module,
        "counts_by_model",
        lambda *a, **k: {"gemini/gemini-3-flash-preview": 42},
    )
    backend.enqueue_batch([job])
    policy = json.loads(submitted["jobs"][0]["policy_json"])
    assert policy["input_tokens_by_model"] == {"gemini/gemini-3-flash-preview": 42}
    assert policy["input_token_count_source"] == "tokenizer-v1"

    submitted.clear()
    monkeypatch.setattr(llm_module, "counts_by_model", lambda *a, **k: {})
    backend.enqueue_batch([job])
    policy = json.loads(submitted["jobs"][0]["policy_json"])
    assert "input_tokens_by_model" not in policy
    assert "input_token_count_source" not in policy


def test_chat_judge_enqueue_sends_counts_with_the_resolved_contract(monkeypatch):
    from citypods.compute import token_count
    from citypods.compute.llm import _job_schema, contract_payload
    from citypods.compute.structured import response_model
    from citypods.judging.backends import ChatJudgeBackend, Item, Packet
    from citypods.judging.tasks import QuestionSpec, Subject, make_evidence

    monkeypatch.setenv("CITYPODS_TOKEN_COUNT", "1")
    monkeypatch.setattr(token_count, "_ENCODERS", {})
    monkeypatch.setattr(token_count, "_COUNTS", {})
    monkeypatch.setattr(token_count, "_LEARNED_OFFSETS", {})
    monkeypatch.setattr(
        token_count, "_load", lambda _spec: lambda text: max(1, len(text) * 3 // 10)
    )
    qwen = "qwen/qwen3.8-27b"
    subject = Subject("tag", "counted-subject", "ep", None, None, {})
    item = Item(
        QuestionSpec("supported", "validate", "supported?"),
        "T1",
        make_evidence("T1", "w" * 800),
        (subject,),
    )
    packet = Packet("judge:sibling", "sibling", qwen, (item,))
    job = ChatJudgeBackend(max_total_tokens=10_000, max_items=10).build(packet)

    def _job_schema_payload(job):
        payload = contract_payload("judge-answers-v5")
        return {**payload, "schema": _job_schema(job, response_model("judge-answers-v5"))}

    submitted: dict = {}

    def _capture(url, json=None, headers=None, timeout=None):
        submitted.update(json or {})
        return _accept_all(url, json=json, headers=headers, timeout=timeout)

    storage = MockStorage()
    mock_session = MagicMock()
    mock_session.post.side_effect = _capture
    config = LLMBackendConfig(
        model=qwen,
        dispatch_v2_url="https://dispatch-v2.example.com",
        dispatch_v2_auth_token="secret-v2",
    )
    backend = LiteLLMBackend(config, http_session=mock_session, storage=storage)
    backend.enqueue_batch([job])
    policy = json.loads(submitted["jobs"][0]["policy_json"])
    expected = token_count.count_input_tokens(
        qwen,
        job.inputs["messages"],
        # The job's minimum list lengths are part of the request, so they are counted.
        _job_schema_payload(job),
    )
    assert expected is not None
    assert policy["input_tokens_by_model"] == {qwen: expected}
    assert policy["input_token_count_source"] == "tokenizer-v1"


def test_poll_batch_records_one_outcome_row_per_settled_job():
    """review/78 §8.1: what was packed comes from the deferred record, the rest from the Worker;
    a queued job gets no row."""
    from citypods.compute.llm_deferred import write_deferred

    storage = MockStorage()
    storage.put_cas(
        "results/j1/lt1.json",
        json.dumps(
            {
                "choices": [{"message": {"content": "done"}}],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            }
        ).encode(),
        "application/json",
    )
    handles = [
        JobHandle(task="tag", recipe_hash=f"r{n}", backend="llm-dispatch-v2", ref=f"j{n}")
        for n in (1, 2, 3)
    ]
    write_deferred(storage, "r1", handles[0], packet={"items": 4})
    # A re-write without packet facts keeps them.
    write_deferred(storage, "r1", handles[0])
    session = MagicMock()
    session.post.return_value = _mock_response(
        status_code=200,
        json_data={
            "statuses": [
                {
                    "id": "j1",
                    "state": "completed",
                    "result_key": "results/j1/lt1.json",
                    "attempts": 2,
                    "purpose": "judge:sibling",
                    "busy_ms": 900,
                    "response_timeout_routes": {"a": 1},
                },
                {
                    "id": "j2",
                    "state": "failed",
                    "terminal_reason": "timeout_recovery_exhausted",
                },
                {"id": "j3", "state": "queued"},
            ]
        },
    )
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="gemini/gemini-3-flash-preview",
            dispatch_v2_url="https://dispatch-v2.example.com",
        ),
        http_session=session,
        storage=storage,
    )

    backend.poll_batch(handles)

    (body,) = [v for k, v in storage.files.items() if k.startswith("llm_packing/")]
    rows = {row["job_id"]: row for row in map(json.loads, body.decode().splitlines())}
    assert set(rows) == {"j1", "j2"}
    assert rows["j1"]["result"] == "completed" and rows["j1"]["items"] == 4
    assert rows["j1"]["output_tokens"] == 7 and rows["j1"]["busy_ms"] == 900
    assert rows["j1"]["response_timeout_routes"] == {"a": 1}
    assert rows["j2"]["result"] == "failed"
    assert rows["j2"]["terminal_reason"] == "timeout_recovery_exhausted"
