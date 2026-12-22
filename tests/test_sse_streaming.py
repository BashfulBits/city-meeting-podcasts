"""Tests for shared SSE chat-stream assembly, rejection flow, and streaming probes (review/75)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel

from citypods.compute.base import JobHandle, JobResult
from citypods.compute.llm import (
    LiteLLMBackend,
    LLMBackendConfig,
    LLMDispatchTerminalError,
    LLMStructuredOutputError,
)
from citypods.compute.sse import (
    assemble_chat_stream,
    assemble_chat_stream_chunks,
    stream_request_timeout,
    structured_reply_problem,
)
from citypods.compute.structured import register_response_model
from citypods.llm_rate_probe import RateProbeRunner
from citypods.llm_route_probe import _request as route_probe_request
from scripts.compile_llm_limits import _python_routes


def _sse_frame(obj: Any) -> str:
    body = obj if isinstance(obj, str) else json.dumps(obj)
    return f"data: {body}\n\n"


def _chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "id": "c1",
        "model": "m",
        "created": 1,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        **extra,
    }


def test_assemble_chat_stream_merges_content_reasoning_tool_calls_and_usage() -> None:
    text = (
        ": keep-alive\n\n"
        + _sse_frame(_chunk({"role": "assistant", "reasoning_content": "step 1 "}))
        + _sse_frame(_chunk({"reasoning_content": "step 2"}))
        + _sse_frame(_chunk({"content": '{"ok":'}))
        + _sse_frame(_chunk({"content": "true}"}, "stop"))
        + _sse_frame(
            {
                "id": "c1",
                "choices": [],
                "usage": {"prompt_tokens": 11, "completion_tokens": 7},
            }
        )
        + "data: [DONE]\n\n"
    ).replace("\n\n", "\r\n\r\n")
    parts = [text[:23].encode(), text[23:120].encode(), text[120:].encode()]
    out = assemble_chat_stream(parts)
    assert out["choices"][0]["message"]["content"] == '{"ok":true}'
    assert out["choices"][0]["message"]["reasoning_content"] == "step 1 step 2"
    assert out["choices"][0]["finish_reason"] == "stop"
    assert out["usage"] == {"prompt_tokens": 11, "completion_tokens": 7}

    tool_stream = (
        _sse_frame(
            _chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "t1",
                            "function": {"name": "lookup", "arguments": '{"q":'},
                        }
                    ]
                }
            )
        )
        + _sse_frame(
            _chunk({"tool_calls": [{"index": 0, "function": {"arguments": '"x"}'}}]}, "tool_calls")
        )
        + "data: [DONE]\n\n"
    )
    tool_out = assemble_chat_stream(tool_stream)
    assert tool_out["choices"][0]["message"]["tool_calls"] == [
        {
            "id": "t1",
            "type": "function",
            "function": {"name": "lookup", "arguments": '{"q":"x"}'},
        }
    ]


def test_assemble_chat_stream_preserves_reasoning_key_errors_and_limits() -> None:
    alt = _sse_frame(_chunk({"reasoning": "hmm"})) + _sse_frame(_chunk({"content": "ok"}, "stop"))
    out = assemble_chat_stream(alt)
    assert out["choices"][0]["message"]["reasoning"] == "hmm"

    err = _sse_frame(_chunk({"content": "x"})) + _sse_frame({"error": {"message": "boom"}})
    assert assemble_chat_stream(err) == {"error": {"message": "boom"}}

    with pytest.raises(ValueError, match="stream_ended_early"):
        assemble_chat_stream(_sse_frame(_chunk({"content": "partial"})))

    with pytest.raises(ValueError, match="stream_too_large"):
        assemble_chat_stream(_sse_frame(_chunk({"content": "x" * 200}, "stop")), max_bytes=50)


def test_assemble_chat_stream_chunks_accepts_dicts_and_model_dump() -> None:
    class FakeChunk:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def model_dump(self) -> dict[str, Any]:
            return self._payload

    out = assemble_chat_stream_chunks(
        [
            _chunk({"content": "hi"}),
            FakeChunk(_chunk({"content": "!"}, "stop")),
        ]
    )
    assert out["choices"][0]["message"]["content"] == "hi!"
    assert out["choices"][0]["finish_reason"] == "stop"

    with pytest.raises(ValueError, match="stream_ended_early"):
        assemble_chat_stream_chunks([_chunk({"content": "partial"})])


def test_assemble_chat_stream_handles_split_crlf_and_utf8() -> None:
    first = (
        f"data: {json.dumps(_chunk({'content': 'café'}), ensure_ascii=False)}\r\n\r\n"
    ).encode()
    done = b"data: [DONE]\r\n\r\n"
    # Split inside the 2-byte UTF-8 sequence for 'é' and inside the CRLF separator.
    e_pos = first.index("é".encode())
    crlf_pos = first.index(b"\r\n\r\n")
    parts = [
        first[: e_pos + 1],
        first[e_pos + 1 : crlf_pos + 1],
        first[crlf_pos + 1 : crlf_pos + 3],
        first[crlf_pos + 3 :],
        done,
    ]
    out = assemble_chat_stream(parts)
    assert out["choices"][0]["message"]["content"] == "café"


def test_structured_reply_problem_matches_worker_classification() -> None:
    def _wrap(content: Any) -> dict[str, Any]:
        return {"choices": [{"message": {"content": content}}]}

    assert structured_reply_problem(_wrap(None)) == "structured_output_empty"
    assert structured_reply_problem(_wrap("   ")) == "structured_output_empty"
    assert (
        structured_reply_problem(_wrap("<think>only thoughts</think>")) == "structured_output_empty"
    )
    assert structured_reply_problem(_wrap('```json\n{"a": 1}')) == "structured_output_invalid"
    assert structured_reply_problem(_wrap("not json")) == "structured_output_invalid"
    assert structured_reply_problem(_wrap('{"a": 1}')) is None
    assert structured_reply_problem(_wrap('<think>plan</think>\n```json\n{"a": 1}\n```')) is None


def test_stream_request_timeout_uses_route_timeout_only_when_streaming() -> None:
    assert (
        stream_request_timeout({"stream_response": True, "response_timeout_seconds": 780}, 15)
        == 780.0
    )
    assert (
        stream_request_timeout({"stream_response": False, "response_timeout_seconds": 780}, 15)
        == 15.0
    )
    assert stream_request_timeout({"stream_response": True}, 15) == 15.0


def test_compile_python_routes_emits_stream_response_with_override() -> None:
    compiled = {
        "_metadata": {},
        "providers": {
            "beatapi": {
                "api_base": "https://api.beatapi.io/v1",
                "chat_path": "/chat/completions",
                "stream_response": True,
                "accounts": [{"id": "primary", "api_key_env": "BEAT_KEY"}],
            }
        },
        "routes": [
            {
                "route_id": "r_stream",
                "model": "beatapi/a",
                "provider": "beatapi",
                "upstream_model": "a",
                "input_context_limit": 1000,
                "output_context_limit": 1000,
            },
            {
                "route_id": "r_plain",
                "model": "beatapi/b",
                "provider": "beatapi",
                "upstream_model": "b",
                "stream_response": False,
                "input_context_limit": 1000,
                "output_context_limit": 1000,
            },
        ],
    }
    by_id = {r["route_id"]: r for r in _python_routes(compiled)["routes"]}
    assert by_id["r_stream"].get("stream_response") is True
    assert "stream_response" not in by_id["r_plain"]


class _FakeStorage:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = dict(objects)
        self.deleted: list[str] = []

    def get_bytes(self, key: str) -> tuple[bytes, str] | None:
        data = self.objects.get(key)
        return (data, "etag") if data is not None else None

    def get_file(self, key: str, dest: Any) -> str | None:
        from pathlib import Path

        data = self.objects.get(key)
        if data is None:
            return None
        Path(dest).write_bytes(data)
        return "etag"

    def put_file(self, key: str, src: Any, *_args: Any, **_: Any) -> str:
        from pathlib import Path

        self.objects[key] = Path(src).read_bytes()
        return "etag"

    def get_json(self, key: str) -> Any:
        raw = self.objects.get(key)
        return json.loads(raw.decode()) if raw is not None else None

    def put_json(self, key: str, value: Any, **_: Any) -> str:
        self.objects[key] = json.dumps(value).encode()
        return "etag"

    def put_json_if_absent(self, key: str, value: Any) -> bool:
        if key in self.objects:
            return False
        self.objects[key] = json.dumps(value).encode()
        return True

    def put_bytes(self, key: str, data: bytes, **_: Any) -> str:
        self.objects[key] = data
        return "etag"

    def delete(self, key: str) -> None:
        self.deleted.append(key)
        self.objects.pop(key, None)


class _FakeResponse:
    def __init__(
        self, status_code: int, payload: Any, headers: dict[str, str] | None = None
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.ok = 200 <= status_code < 300
        self.headers = headers or {"content-type": "application/json"}
        self.text = payload if isinstance(payload, str) else json.dumps(payload)

    def json(self) -> Any:
        return self._payload

    def close(self) -> None:
        pass

    def iter_content(self, chunk_size: int = 16384):  # noqa: ARG002
        data = self.text.encode("utf-8") if isinstance(self.text, str) else self.text
        yield data


class _FakeSession:
    def __init__(self, responder) -> None:
        self.responder = responder
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    def post(self, url: str, json: Any = None, headers: Any = None, **kwargs: Any) -> _FakeResponse:
        self.calls.append((url, {"json": json, "headers": headers}, kwargs))
        return self.responder(url, json, kwargs)


class _Answer(BaseModel):
    ok: bool


def _handle(ref: str, recipe_hash: str) -> JobHandle:
    return JobHandle(
        task="tag",
        recipe_hash=recipe_hash,
        backend="llm-dispatch-v2",
        ref=ref,
        model="beatapi/glm-5.3-flash",
        structured_output="SseTestAnswer",
    )


def _backend(storage: _FakeStorage, session: _FakeSession) -> LiteLLMBackend:
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="beatapi/glm-5.3-flash",
            dispatch_v2_url="https://dispatch.example.test",
            dispatch_v2_auth_token="tok",
            dispatch_v2_client_retire=True,
        ),
        storage=storage,
    )
    backend._session = session  # type: ignore[assignment]
    return backend


def test_poll_batch_chunk_assembles_sse_and_rejects_bad_replies() -> None:
    register_response_model("SseTestAnswer", _Answer)
    valid_sse = (
        _sse_frame(_chunk({"content": '{"ok": true}'}, "stop")) + "data: [DONE]\n\n"
    ).encode()
    empty_sse = (_sse_frame(_chunk({"content": ""}, "stop")) + "data: [DONE]\n\n").encode()
    invalid_sse = (
        _sse_frame(_chunk({"content": "not json"}, "stop")) + "data: [DONE]\n\n"
    ).encode()
    schema_bad_sse = (
        _sse_frame(_chunk({"content": '{"wrong": 1}'}, "stop")) + "data: [DONE]\n\n"
    ).encode()

    storage = _FakeStorage(
        {
            "results/j-ok/l.sse": valid_sse,
            "results/j-empty/l.sse": empty_sse,
            "results/j-inv/l.sse": invalid_sse,
            "results/j-fail/l.sse": empty_sse,
            "results/j-schema/l.sse": schema_bad_sse,
            "results/j-404/l.sse": invalid_sse,
        }
    )
    reject_calls: list[dict[str, Any]] = []
    acked: list[str] = []

    def responder(url: str, body: dict[str, Any], _kwargs: dict[str, Any]) -> _FakeResponse:
        if url.endswith("v2/jobs:poll-batch"):
            return _FakeResponse(
                200,
                {
                    "statuses": [
                        {
                            "id": jid,
                            "state": "completed",
                            "result_key": f"results/{jid}/l.sse",
                            "payload_key": f"payloads/{jid}/request.json",
                            "model": "beatapi/glm-5.3-flash",
                        }
                        for jid in ("j-ok", "j-empty", "j-inv", "j-fail", "j-schema", "j-404")
                    ],
                    "missing": [],
                },
            )
        if url.endswith("v2/jobs:reject-result"):
            reject_calls.append(body)
            if body["id"] == "j-404":
                return _FakeResponse(404, {"error": "not_found"})
            if body["id"] == "j-fail":
                return _FakeResponse(200, {"status": "failed", "id": body["id"]})
            return _FakeResponse(200, {"status": "requeued", "id": body["id"]})
        if url.endswith("v2/jobs:ack-batch"):
            acked.extend(body["ids"])
            return _FakeResponse(200, {"acked": body["ids"]})
        if url.endswith("v2/jobs:retire-batch"):
            return _FakeResponse(200, {"retired": [i["id"] for i in body["items"]]})
        raise AssertionError(f"unexpected URL {url}")

    backend = _backend(storage, _FakeSession(responder))
    handles = [
        _handle("j-ok", "r-ok"),
        _handle("j-empty", "r-empty"),
        _handle("j-inv", "r-inv"),
        _handle("j-fail", "r-fail"),
        _handle("j-schema", "r-schema"),
        _handle("j-404", "r-404"),
    ]
    out = backend._poll_batch_chunk(handles)
    assert isinstance(out["j-ok"], JobResult)
    assert out["j-ok"].output["choices"][0]["message"]["content"] == '{"ok": true}'
    assert out["j-empty"] is None
    assert out["j-inv"] is None
    assert isinstance(out["j-fail"], LLMDispatchTerminalError)
    assert out["j-fail"].terminal_reason is None
    assert out["j-fail"].diagnostic["failure_class"] == "structured_output_empty"
    assert isinstance(out["j-schema"], LLMStructuredOutputError)
    assert isinstance(out["j-404"], LLMStructuredOutputError)

    by_id = {c["id"]: c for c in reject_calls}
    assert set(by_id) == {"j-empty", "j-inv", "j-fail", "j-404"}
    assert by_id["j-empty"]["failure_class"] == "structured_output_empty"
    assert by_id["j-inv"]["failure_class"] == "structured_output_invalid"
    # Payloads for rejected jobs must stay; only the rejected .sse result keys are deleted.
    assert "results/j-empty/l.sse" in storage.deleted
    assert "payloads/j-empty/request.json" not in storage.deleted
    assert "results/j-inv/l.sse" in storage.deleted
    assert "results/j-404/l.sse" not in storage.deleted
    assert acked == []


def test_probes_stream_with_route_timeout_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    sse_body = _sse_frame(_chunk({"content": '{"ok": true}'}, "stop")) + "data: [DONE]\n\n"
    session = _FakeSession(
        lambda _u, _b, _kw: _FakeResponse(
            200, sse_body, headers={"content-type": "text/event-stream"}
        )
    )
    route = {
        "route_id": "beat_glm",
        "provider": "beatapi",
        "api_base": "https://api.beatapi.io/v1",
        "chat_path": "/chat/completions",
        "upstream_model": "glm-5.3-flash-free",
        "api_key_env": "TEST_BEAT_KEY",
        "stream_response": True,
        "response_timeout_seconds": 780,
    }
    monkeypatch.setenv("TEST_BEAT_KEY", "k")

    runner = RateProbeRunner(apply=True, session=session, request_timeout_seconds=15.0)
    resp = runner.send_request(route, "Ping", max_tokens=16)
    assert resp["status"] == 200
    assert resp["body"]["choices"][0]["message"]["content"] == '{"ok": true}'
    _url, req, kwargs = session.calls[-1]
    assert req["json"]["stream"] is True
    assert req["json"]["stream_options"] == {"include_usage": True}
    assert kwargs["stream"] is True
    assert kwargs["timeout"] == 780.0

    import citypods.llm_route_probe as route_probe_mod

    monkeypatch.setattr(
        route_probe_mod,
        "requests",
        type("R", (), {"post": session.post, "RequestException": Exception}),
    )
    r_out = route_probe_request(route, structured=True)
    assert r_out["ok"] is True
    _url2, req2, kwargs2 = session.calls[-1]
    assert req2["json"]["stream"] is True
    assert req2["json"]["stream_options"] == {"include_usage": True}
    assert kwargs2["stream"] is True
    assert kwargs2["timeout"] == 780.0
