"""Shared OpenAI-style SSE chat-completion assembler (review/75).

Used by:
- ``citypods.compute.llm`` when loading raw ``.sse`` results stored by the dispatch Worker.
- Direct chat calls and probes (``llm_rate_probe``, ``llm_route_probe``, ``provider_catalog.probe``)
  for routes configured with ``stream_response: true``.
"""

from __future__ import annotations

import codecs
import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from citypods.compute.structured import parse_structured_json

_THOUGHT_BLOCK_RE = re.compile(
    r"^\s*<(?P<tag>think|thought)>.*?</(?P=tag)>", re.IGNORECASE | re.DOTALL
)
MAX_STREAM_BYTES = 16 * 1024 * 1024


def _apply_sse_frame(
    frame: str,
    state: dict[str, Any],
) -> None:
    data_lines = []
    for line in frame.split("\n"):
        if not line.startswith("data:"):
            continue
        payload = line[5:]
        if payload.startswith(" "):
            payload = payload[1:]
        data_lines.append(payload)
    if not data_lines:
        return
    data = "\n".join(data_lines)
    if data == "[DONE]":
        state["done"] = True
        return
    try:
        chunk = json.loads(data)
    except (TypeError, ValueError):
        return
    if not isinstance(chunk, dict):
        return
    if chunk.get("error"):
        state["error_body"] = {"error": chunk["error"]}
        return
    if state["id"] is None and chunk.get("id") is not None:
        state["id"] = chunk["id"]
    if state["model"] is None and chunk.get("model") is not None:
        state["model"] = chunk["model"]
    if state["created"] is None and chunk.get("created") is not None:
        state["created"] = chunk["created"]
    if chunk.get("usage"):
        state["usage"] = chunk["usage"]
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return
    choice = choices[0]
    if not isinstance(choice, dict):
        return
    delta = choice.get("delta") or {}
    if isinstance(delta, dict):
        content = delta.get("content")
        if isinstance(content, str):
            state["content"].append(content)
        for key in ("reasoning_content", "reasoning"):
            piece = delta.get(key)
            if isinstance(piece, str):
                state["reasoning_key"] = key
                state["reasoning"].append(piece)
        tool_calls = delta.get("tool_calls")
        if isinstance(tool_calls, list):
            slots: dict[int, dict[str, Any]] = state["tool_calls"]
            for call in tool_calls:
                if not isinstance(call, dict):
                    continue
                idx = call.get("index", 0)
                if not isinstance(idx, int) or idx < 0:
                    idx = 0
                slot = slots.setdefault(
                    idx,
                    {
                        "id": call.get("id"),
                        "type": call.get("type") or "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if call.get("id"):
                    slot["id"] = call["id"]
                fn = call.get("function")
                if isinstance(fn, dict):
                    if isinstance(fn.get("name"), str):
                        slot["function"]["name"] += fn["name"]
                    if isinstance(fn.get("arguments"), str):
                        slot["function"]["arguments"] += fn["arguments"]
    finish_reason = choice.get("finish_reason")
    if finish_reason:
        state["finish_reason"] = finish_reason


def assemble_chat_stream(
    source: bytes | bytearray | str | Iterable[bytes | str],
    *,
    max_bytes: int = MAX_STREAM_BYTES,
) -> dict[str, Any]:
    """Rebuild a single ``chat.completion`` JSON object from OpenAI-style SSE frames.

    Mirrors ``workers/llm-dispatch-v2/src/gateway.js:assembleChatStream``:
    - Merges ``delta.content``, ``delta.reasoning_content`` / ``delta.reasoning``, and
      ``delta.tool_calls``.
    - Returns ``{"error": ...}`` when a mid-stream error frame is seen.
    - Raises ``ValueError("stream_ended_early")`` if neither ``[DONE]`` nor ``finish_reason``
      is observed.
    - Raises ``ValueError("stream_too_large")`` if the raw byte stream exceeds ``max_bytes``.
    """
    if isinstance(source, (bytes, bytearray)):
        chunks: Iterable[bytes | str] = (bytes(source),)
    elif isinstance(source, str):
        chunks = (source,)
    else:
        chunks = source

    state: dict[str, Any] = {
        "id": None,
        "model": None,
        "created": None,
        "usage": None,
        "finish_reason": None,
        "done": False,
        "error_body": None,
        "content": [],
        "reasoning": [],
        "reasoning_key": "reasoning_content",
        "tool_calls": {},
    }
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    raw_bytes = 0
    for chunk in chunks:
        if not chunk:
            continue
        if isinstance(chunk, (bytes, bytearray)):
            raw_bytes += len(chunk)
            if raw_bytes > max_bytes:
                raise ValueError("stream_too_large")
            text = decoder.decode(bytes(chunk), final=False)
        else:
            raw_bytes += len(chunk.encode("utf-8"))
            if raw_bytes > max_bytes:
                raise ValueError("stream_too_large")
            text = chunk
        buffer += text
        # Normalize CRLF while holding back a trailing '\r' so a '\r\n\r\n' split across chunks
        # never degrades into '\n\r\n' and merges a frame with [DONE].
        trailing_cr = buffer.endswith("\r")
        if trailing_cr:
            buffer = buffer[:-1]
        buffer = buffer.replace("\r\n", "\n")
        while (at := buffer.find("\n\n")) >= 0:
            _apply_sse_frame(buffer[:at], state)
            buffer = buffer[at + 2 :]
        if trailing_cr:
            buffer += "\r"
    tail_text = decoder.decode(b"", final=True)
    if tail_text:
        buffer += tail_text
    buffer = buffer.replace("\r\n", "\n")
    while (at := buffer.find("\n\n")) >= 0:
        _apply_sse_frame(buffer[:at], state)
        buffer = buffer[at + 2 :]
    if buffer.strip():
        _apply_sse_frame(buffer, state)

    if state["error_body"] is not None:
        return state["error_body"]
    if not state["done"] and not state["finish_reason"]:
        raise ValueError("stream_ended_early")

    message: dict[str, Any] = {
        "role": "assistant",
        "content": "".join(state["content"]),
    }
    if state["reasoning"]:
        message[state["reasoning_key"]] = "".join(state["reasoning"])
    if state["tool_calls"]:
        message["tool_calls"] = [state["tool_calls"][idx] for idx in sorted(state["tool_calls"])]
    result: dict[str, Any] = {
        "id": state["id"],
        "object": "chat.completion",
        "created": state["created"],
        "model": state["model"],
        "choices": [
            {
                "index": 0,
                "message": message,
                "finish_reason": state["finish_reason"],
            }
        ],
    }
    if state["usage"] is not None:
        result["usage"] = state["usage"]
    return result


def assemble_chat_stream_chunks(
    chunks: Iterable[Any],
    *,
    max_bytes: int = MAX_STREAM_BYTES,
) -> dict[str, Any]:
    """Assemble streamed chunk objects (e.g. LiteLLM) using :func:`assemble_chat_stream`."""

    def _frames() -> Iterable[str]:
        for chunk in chunks:
            if isinstance(chunk, Mapping):
                data = dict(chunk)
            else:
                dump = getattr(chunk, "model_dump", None) or getattr(chunk, "to_dict", None)
                if callable(dump):
                    data = dump()
                else:
                    raise TypeError(f"unsupported stream chunk type: {type(chunk).__name__}")
            yield f"data: {json.dumps(data)}\n\n"

    return assemble_chat_stream(_frames(), max_bytes=max_bytes)


def is_event_stream_response(headers: Mapping[str, Any]) -> bool:
    """True when the response Content-Type header declares ``text/event-stream``."""
    for key, value in headers.items():
        if str(key).lower() == "content-type":
            return "text/event-stream" in str(value or "").lower()
    return False


def assemble_chat_stream_response(
    response: Any,
    *,
    chunk_size: int = 16384,
    max_bytes: int = MAX_STREAM_BYTES,
) -> dict[str, Any]:
    """Read a ``requests.Response``: assemble SSE if ``text/event-stream``, else parse JSON."""
    if not getattr(response, "ok", False) or not is_event_stream_response(
        getattr(response, "headers", {})
    ):
        return response.json()
    return assemble_chat_stream(response.iter_content(chunk_size=chunk_size), max_bytes=max_bytes)


def _assistant_text(output: Mapping[str, Any]) -> str | None:
    choices = output.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, Mapping):
        return None
    message = first.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, str):
                parts.append(part)
            elif isinstance(part, Mapping) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "".join(parts)
    return None


def structured_reply_problem(output: Mapping[str, Any]) -> str | None:
    """Classify a structured reply as empty or invalid JSON, matching the Worker's check.

    Returns ``"structured_output_empty"``, ``"structured_output_invalid"``, or ``None``.
    Matches ``workers/llm-dispatch-v2/src/structured_output.js:structuredReplyProblem``.
    Does NOT run Pydantic schema validation -- schema mismatches are handled separately by
    ``schema-retry``.
    """
    raw = _assistant_text(output)
    if raw is None or not raw.strip():
        return "structured_output_empty"
    stripped = _THOUGHT_BLOCK_RE.sub("", raw.lstrip("\ufeff"), count=1).strip()
    if not stripped:
        return "structured_output_empty"
    try:
        parse_structured_json(raw, context="streamed structured response")
    except (ValueError, TypeError):
        return "structured_output_invalid"
    return None


def stream_request_timeout(route: Mapping[str, Any] | Any, default: float) -> float:
    """Return a probe deadline for a route: ``response_timeout_seconds`` if it streams."""
    if isinstance(route, Mapping):
        streams = route.get("stream_response") is True
        raw_timeout = route.get("response_timeout_seconds")
    else:
        streams = getattr(route, "stream_response", False) is True
        raw_timeout = getattr(route, "response_timeout_seconds", None)
    if streams and isinstance(raw_timeout, (int, float)) and raw_timeout > 0:
        return float(raw_timeout)
    return float(default)


__all__ = [
    "MAX_STREAM_BYTES",
    "assemble_chat_stream",
    "assemble_chat_stream_chunks",
    "assemble_chat_stream_response",
    "is_event_stream_response",
    "stream_request_timeout",
    "structured_reply_problem",
]
