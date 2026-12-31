"""Count a prompt's input tokens with the model's own tokenizer (``config/tokenizers.yml``).

Every failure answers ``None``: the job is still submitted, and the Worker sizes it from its
calibrated chars/4 ratio as before. ``CITYPODS_TOKEN_COUNT=0`` turns counting off.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

TOKEN_COUNT_ENV = "CITYPODS_TOKEN_COUNT"
CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "tokenizers.yml"
# Kimi's published split pattern (tokenization_kimi.py), restated so no repository code is run.
_KIMI_PATTERN = (
    r"[\p{Han}]+|(?i:'s|'t|'re|'ve|'m|'ll|'d)|[^\r\n\p{L}\p{N}]?\p{L}+|\p{N}{1,3}|"
    r" ?[^\s\p{L}\p{N}]+[\r\n]*|\s*[\r\n]+|\s+(?!\S)|\s+"
)
_LOCK = threading.Lock()
_ENCODERS: dict[str, Callable[[str], int] | None] = {}
_COUNTS: dict[tuple[str, bytes], int] = {}
_MAX_CACHED_COUNTS = 4096
# A tokenizer file is a few megabytes. A download that has not finished by now has stalled: on
# 2026-12-30 one hung every worker thread until the agenda lane's 225-minute step timeout.
_LOAD_TIMEOUT_SECONDS = 120.0
# Learned positive under-count per canonical model from Worker calibration preflight; used only
# for local packet sizing/splitting, never added to the raw counts sent with jobs (the Worker adds
# it once on receipt).
_LEARNED_OFFSETS: dict[str, int] = {}


def set_learned_offsets(offsets: Mapping[str, Any]) -> None:
    """Update cached Worker-learned tokenizer offsets for the given models.

    A zero or invalid value clears that model's cached offset so an expired Worker
    offset cannot leave a stale producer-side addition behind.
    """
    with _LOCK:
        for model, delta in offsets.items():
            key = str(model)
            if isinstance(delta, (int, float)) and not isinstance(delta, bool) and delta > 0:
                _LEARNED_OFFSETS[key] = int(delta)
            else:
                _LEARNED_OFFSETS.pop(key, None)


def learned_offset(model: str) -> int:
    """Learned tokenizer under-count for ``model`` in provider tokens (0 when none)."""
    with _LOCK:
        return _LEARNED_OFFSETS.get(model, 0)


def enabled() -> bool:
    return os.environ.get(TOKEN_COUNT_ENV, "1").strip().lower() not in {"0", "false", "off", "no"}


@lru_cache(maxsize=1)
def _config() -> Mapping[str, Any]:
    """``config/tokenizers.yml``; empty when it cannot be read."""
    try:
        return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(f"::warning title=Tokenizer configuration unreadable::{type(exc).__name__}")
        return {}


@lru_cache(maxsize=1)
def _specs() -> dict[str, tuple[str, Mapping[str, Any]]]:
    """Logical chat model name -> (family, spec)."""
    data = _config()
    return {
        str(model): (family, spec)
        for family, spec in (data.get("tokenizers") or {}).items()
        for model in spec.get("models") or ()
    }


def _load(spec: Mapping[str, Any]) -> Callable[[str], int]:
    if encoding := spec.get("tiktoken_encoding"):
        import tiktoken

        encoder = tiktoken.get_encoding(encoding)
        return lambda text: len(encoder.encode(text, disallowed_special=()))
    from huggingface_hub import hf_hub_download

    filename = spec.get("file") or "tokenizer.json"
    # token=False: every pinned repository is public, so a stray credential is never sent.
    path = hf_hub_download(spec["repo"], filename, revision=spec["revision"], token=False)
    if filename == "tiktoken.model":
        import tiktoken
        from tiktoken.load import load_tiktoken_bpe

        encoder = tiktoken.Encoding(
            name=spec["repo"],
            pat_str=_KIMI_PATTERN,
            mergeable_ranks=load_tiktoken_bpe(path),
            special_tokens={},
        )
        return lambda text: len(encoder.encode(text, disallowed_special=()))
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(path)
    tokenizer.no_truncation()
    return lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids)


def _load_within(spec: Mapping[str, Any], seconds: float) -> Callable[[str], int]:
    """:func:`_load` with a deadline; a stalled load is abandoned on its daemon thread."""
    outcome: list[tuple[Callable[[str], int] | None, BaseException | None]] = []

    def load() -> None:
        try:
            outcome.append((_load(spec), None))
        except BaseException as exc:  # noqa: BLE001 -- re-raised on the calling thread
            outcome.append((None, exc))

    thread = threading.Thread(target=load, name="tokenizer-load", daemon=True)
    thread.start()
    thread.join(seconds)
    if not outcome:
        raise TimeoutError(f"tokenizer not loaded within {seconds:.0f}s")
    encoder, error = outcome[0]
    if error is not None:
        raise error
    return encoder


def _encoder(family: str, spec: Mapping[str, Any]) -> Callable[[str], int] | None:
    with _LOCK:
        if family not in _ENCODERS:
            try:
                _ENCODERS[family] = _load_within(spec, _LOAD_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001 -- counting is optional; say why once
                print(
                    f"::warning title=Tokenizer unavailable::{family}: {type(exc).__name__}",
                    flush=True,
                )
                _ENCODERS[family] = None
        return _ENCODERS[family]


def count_text(model: str, text: str) -> int | None:
    """Tokens ``model``'s tokenizer makes of ``text`` (no wrapper overhead), or None."""
    entry = _specs().get(model)
    return None if entry is None else _count(*entry, text)


def is_countable(model: str) -> bool:
    """Whether ``model`` has an enabled, loadable tokenizer for chat requests."""
    if not enabled():
        return False
    entry = _specs().get(model)
    return entry is not None and _encoder(*entry) is not None


def _count(family: str, spec: Mapping[str, Any], text: str) -> int | None:
    if not enabled():
        return None
    key = (family, hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest())
    if (cached := _COUNTS.get(key)) is not None:
        return cached
    encode = _encoder(family, spec)
    if encode is None:
        return None
    try:
        count = encode(text)
    except Exception:  # noqa: BLE001 -- e.g. a lone surrogate; the ratio fallback still applies
        return None
    if len(_COUNTS) >= _MAX_CACHED_COUNTS:
        _COUNTS.clear()
    _COUNTS[key] = count
    return count


def overhead(model: str) -> int:
    entry = _specs().get(model)
    return int(entry[1].get("overhead") or 0) if entry else 0


def count_input_tokens(
    model: str,
    messages: Sequence[Mapping[str, Any]],
    structured_output: Mapping[str, Any] | None = None,
    tools: Sequence[Mapping[str, Any]] | None = None,
    *,
    include_offset: bool = False,
) -> int | None:
    """The provider's prompt tokens expected for one request on ``model``, or None.

    The output contract is counted too: some routes put it in the prompt, and where they do not
    the count is a few hundred tokens high."""
    texts = [
        content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
        for content in (message.get("content", "") for message in messages)
    ]
    if structured_output:
        texts.append(json.dumps(structured_output))
    if tools:
        texts.append(json.dumps(tools))
    total = overhead(model)
    for text in texts:
        count = count_text(model, text)
        if count is None:
            return None
        total += count
    return total + (learned_offset(model) if include_offset else 0)


def counts_by_model(
    models: Sequence[str],
    messages: Sequence[Mapping[str, Any]],
    structured_output: Mapping[str, Any] | None = None,
    tools: Sequence[Mapping[str, Any]] | None = None,
    *,
    include_offset: bool = False,
) -> dict[str, int]:
    """``count_input_tokens`` for every model a job may run on; uncountable models are left out."""
    if not messages:
        return {}
    counted = {
        model: count_input_tokens(
            model, messages, structured_output, tools, include_offset=include_offset
        )
        for model in dict.fromkeys(models)
    }
    return {model: count for model, count in counted.items() if count is not None}


def count_typed_tokens(
    model: str, request: Mapping[str, Any], *, include_offset: bool = False
) -> int | None:
    """The input tokens expected for a typed-question request ``{state, questions}``, or None."""
    rule = (_config().get("typed") or {}).get(model)
    questions = request.get("questions")
    if not rule or not isinstance(questions, Mapping) or not questions:
        return None
    family = rule["tokenizer"]
    spec = (_config().get("tokenizers") or {}).get(family)
    if not spec:
        return None
    state = request.get("state")
    if not isinstance(state, str):
        state = json.dumps(state, ensure_ascii=False) if state else rule.get("empty_state", "")
    if rule.get("questions") == "json":
        texts = [json.dumps(questions, ensure_ascii=False)]
    else:
        texts = [
            str(question.get(part) if part == "instructions" else json.dumps(question[part]))
            for question in questions.values()
            for part in ("instructions", "criteria")
            if isinstance(question, Mapping) and question.get(part)
        ]
    counts = [_count(family, spec, text) for text in (state, *texts)]
    if any(count is None for count in counts):
        return None
    state_tokens, *question_tokens = counts
    default_per_q = int(rule["per_question"])
    by_type = rule.get("per_question_by_type") or {}
    base_by_type = rule.get("base_by_type") or {}
    seen_types = {
        q.get("type") for q in questions.values() if isinstance(q, Mapping) and q.get("type")
    }
    type_base = sum(int(base_by_type.get(q_type, 0)) for q_type in seen_types)
    question_overhead = sum(
        int(by_type.get(q.get("type"), default_per_q)) if isinstance(q, Mapping) else default_per_q
        for q in questions.values()
    )
    return (
        state_tokens
        + int(rule["question_passes"]) * sum(question_tokens)
        + int(rule["base"])
        + type_base
        + question_overhead
    ) + (learned_offset(model) if include_offset else 0)


def typed_counts_by_model(
    models: Sequence[str], request: Mapping[str, Any], *, include_offset: bool = False
) -> dict[str, int]:
    """``count_typed_tokens`` for every model a typed job may run on."""
    counted = {
        model: count_typed_tokens(model, request, include_offset=include_offset)
        for model in dict.fromkeys(models)
    }
    return {model: count for model, count in counted.items() if count is not None}


def typed_fixed_tokens(model: str, *, include_offset: bool = False) -> int | None:
    """What a typed request costs on ``model`` before its first question (state left empty)."""
    rule = (_config().get("typed") or {}).get(model)
    if not rule:
        return None
    spec = (_config().get("tokenizers") or {}).get(rule["tokenizer"])
    state = _count(rule["tokenizer"], spec, rule.get("empty_state", "")) if spec else None
    if state is None:
        return None
    total = state + int(rule["base"])
    return total + (learned_offset(model) if include_offset else 0)
