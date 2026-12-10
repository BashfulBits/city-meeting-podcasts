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


def enabled() -> bool:
    return os.environ.get(TOKEN_COUNT_ENV, "1").strip().lower() not in {"0", "false", "off", "no"}


@lru_cache(maxsize=1)
def _specs() -> dict[str, tuple[str, Mapping[str, Any]]]:
    """Logical model name -> (family, spec); empty when the configuration cannot be read."""
    try:
        data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        print(f"::warning title=Tokenizer configuration unreadable::{type(exc).__name__}")
        return {}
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


def _encoder(family: str, spec: Mapping[str, Any]) -> Callable[[str], int] | None:
    with _LOCK:
        if family not in _ENCODERS:
            try:
                _ENCODERS[family] = _load(spec)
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
    if entry is None or not enabled():
        return None
    family, spec = entry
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
    return total


def counts_by_model(
    models: Sequence[str],
    messages: Sequence[Mapping[str, Any]],
    structured_output: Mapping[str, Any] | None = None,
    tools: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, int]:
    """``count_input_tokens`` for every model a job may run on; uncountable models are left out."""
    if not messages:
        return {}
    counted = {
        model: count_input_tokens(model, messages, structured_output, tools)
        for model in dict.fromkeys(models)
    }
    return {model: count for model, count in counted.items() if count is not None}
