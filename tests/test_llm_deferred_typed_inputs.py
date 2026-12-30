"""A deferred judge packet is rebuilt as the request it was, not as a chat prompt."""

import json
from unittest.mock import MagicMock

import pytest

from citypods.compute.base import InferenceJob, JobHandle
from citypods.compute.llm import (
    LiteLLMBackend,
    LLMBackendConfig,
    _job_schema,
    _messages,
)
from citypods.compute.llm_deferred import look_up_deferred, write_deferred
from citypods.compute.llm_policy import (
    DeferredLLMRequest,
    LLMRequestPolicy,
    restored_typed_inputs,
    typed_job_inputs,
)
from scripts.llm_deferred_sweep import _job_from_deferred_handle
from tests._cas_fake import MemStorage

SYSTEMONE = {"state": {}, "questions": {"subj:best:T1": {"type": "choice"}}}
ANCHOR = LLMRequestPolicy(purpose="judge:anchor")


def _handle(deferred: DeferredLLMRequest) -> JobHandle:
    return JobHandle(
        task="judge",
        recipe_hash="typed",
        backend="llm-dispatch-v2",
        ref="deferred-daily-cap-typed",
        deferred_request=deferred,
    )


def _capsule(inputs: dict, policy: LLMRequestPolicy = ANCHOR) -> DeferredLLMRequest:
    job = InferenceJob(task="judge", inputs=inputs, recipe_hash="typed")
    return DeferredLLMRequest(
        messages=tuple(_messages(job)), policy=policy, typed_inputs=typed_job_inputs(inputs)
    )


def test_stored_capsule_rebuilds_the_typed_inputs():
    karpo = {"schema_version": 1, "rows_by_qid": {"subj:best:T1": {"task": "best"}}}
    inputs = {"systemone": SYSTEMONE, "karpo": karpo, "schema_min_items": {"checks": 2}}
    storage = MemStorage()
    write_deferred(storage, "typed", _handle(_capsule(inputs)))

    rebuilt = _job_from_deferred_handle(look_up_deferred(storage, "typed"))

    assert {key: rebuilt.inputs[key] for key in inputs} == inputs


def test_capsule_written_before_typed_inputs_recovers_the_anchor_question_set():
    legacy = DeferredLLMRequest(
        messages=({"role": "user", "content": json.dumps(SYSTEMONE, sort_keys=True)},),
        policy=ANCHOR,
    )

    assert restored_typed_inputs(legacy) == {"systemone": SYSTEMONE}
    payload = LiteLLMBackend()._payload(
        _job_from_deferred_handle(_handle(legacy)),
        resolved_model="gemini/gemini-decision-1",
        schema_only=True,
    )
    assert payload["systemone"] == SYSTEMONE and "messages" not in payload


@pytest.mark.parametrize(
    ("content", "purpose"),
    [
        ("Which quote is best?", "judge:anchor"),
        ('{"questions": {}}', "judge:anchor"),
        (json.dumps(SYSTEMONE), "judge:sibling"),
    ],
)
def test_an_ordinary_prompt_is_not_mistaken_for_a_question_set(content, purpose):
    deferred = DeferredLLMRequest(
        messages=({"role": "user", "content": content},),
        policy=LLMRequestPolicy(purpose=purpose),
    )

    assert restored_typed_inputs(deferred) == {}


def test_rebuilt_job_keeps_its_list_minimums():
    pytest.importorskip("pydantic")
    from pydantic import BaseModel

    class Reply(BaseModel):
        checks: list[str]

    capsule = _capsule(
        {"messages": [{"role": "user", "content": "q"}], "schema_min_items": {"checks": 3}}
    )

    schema = _job_schema(_job_from_deferred_handle(_handle(capsule)), Reply)

    assert schema["properties"]["checks"]["minItems"] == 3


def test_a_packet_the_worker_refused_to_ingest_is_resubmitted_as_the_same_request():
    """2026-12-30: 160 anchor packets refused by the ingress reservation came back as chat."""
    storage = MemStorage()

    def post(url, json=None, headers=None, timeout=None):
        rejected = [
            {"id": j["id"], "reason": "ingress_write_budget_reserved"} for j in json["jobs"]
        ]
        return MagicMock(status_code=200, json=lambda: {"accepted": [], "rejected": rejected})

    session = MagicMock()
    session.post.side_effect = post
    backend = LiteLLMBackend(
        LLMBackendConfig(dispatch_v2_url="https://w.example"),
        http_session=session,
        storage=storage,
    )
    job = InferenceJob(
        task="judge",
        inputs={"systemone": SYSTEMONE, "llm_policy": ANCHOR, "max_tokens": 1},
        recipe_hash="typed",
    )
    backend.enqueue_batch([job])

    rebuilt = _job_from_deferred_handle(look_up_deferred(storage, "typed"))

    assert rebuilt.inputs["systemone"] == SYSTEMONE
