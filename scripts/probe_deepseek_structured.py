"""Manual probe: which structured-output request shape does DeepSeek V4.1 (BeatAPI) honour?

Replays the two moments merge contracts (summary merge, quote ranking) against one route in
several request shapes, with thinking at the route default and disabled, and records the raw
reply plus whether it parses and validates against the production Pydantic contract.

Shapes (see api-docs.deepseek.com/guides/json_mode and /guides/tool_calls):
  prompt_only      schema in the system prompt, no response_format (today's BeatAPI route)
  json_object      {"type": "json_object"} + schema in the prompt
  json_schema      {"type": "json_schema", "json_schema": {name, schema}} (production shape)
  json_schema_strict  same with ``strict: true`` and a strict-mode-safe schema
  tool_strict      forced function call with ``strict: true`` (DeepSeek's schema-enforced mode)

Run with the provider paused on the Worker and spaced calls (1 rpm route). Raw replies are
written next to the summary, not to the repo's committed paths.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import requests

from citypods.compute.structured import parse_structured_json, response_model
from citypods.compute.structured_shaping import messages_with_schema
from citypods.moments_split import (
    RANKING_CONTRACT,
    SUMMARY_MERGE_CONTRACT,
    build_ranking_messages,
    build_summary_merge_messages,
    ensure_merge_contracts,
)

API_BASE = "https://api.beatapi.io/v1/chat/completions"
UPSTREAM = "deepseek-v4.1-flash-free"
STRICT_DROP = frozenset({"minLength", "maxLength", "minItems", "maxItems", "default", "title"})


def strict_schema(node: Any) -> Any:
    """Strict-mode-safe: no length/item bounds; every property required; no extra keys."""
    if isinstance(node, dict):
        out = {k: strict_schema(v) for k, v in node.items() if k not in STRICT_DROP}
        if out.get("type") == "object" and "properties" in out:
            out["required"] = list(out["properties"])
            out["additionalProperties"] = False
        return out
    if isinstance(node, list):
        return [strict_schema(v) for v in node]
    return node


def build_request(
    shape: str,
    contract: str,
    messages: list[dict],
    thinking: str,
    effort: str | None = None,
    max_tokens: int = 4096,
) -> dict:
    model = response_model(contract)
    schema = model.model_json_schema()
    body: dict[str, Any] = {"model": UPSTREAM, "max_tokens": max_tokens}
    if shape == "prompt_only":
        body["messages"] = messages_with_schema(messages, schema)
    elif shape == "json_object":
        body["messages"] = messages_with_schema(messages, schema)
        body["response_format"] = {"type": "json_object"}
    elif shape == "json_schema":
        body["messages"] = messages_with_schema(messages, schema)
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": contract, "schema": schema},
        }
    elif shape == "json_schema_strict":
        safe = strict_schema(copy.deepcopy(schema))
        body["messages"] = messages_with_schema(messages, safe)
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": contract, "strict": True, "schema": safe},
        }
    elif shape == "tool_strict":
        safe = strict_schema(copy.deepcopy(schema))
        body["messages"] = messages
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": "return_result",
                    "description": "Return the structured result.",
                    "strict": True,
                    "parameters": safe,
                },
            }
        ]
        body["tool_choice"] = {"type": "function", "function": {"name": "return_result"}}
    else:
        raise ValueError(shape)
    if thinking == "disabled":
        body["thinking"] = {"type": "disabled"}
    if effort:
        body["reasoning_effort"] = effort
    return body


def run_cell(
    shape: str,
    contract: str,
    messages: list[dict],
    thinking: str,
    key: str,
    effort: str | None = None,
    max_tokens: int = 4096,
) -> dict:
    body = build_request(shape, contract, messages, thinking, effort, max_tokens)
    started = time.time()
    row: dict[str, Any] = {
        "shape": shape,
        "contract": contract,
        "thinking": thinking,
        "effort": effort,
        "max_tokens": max_tokens,
    }
    try:
        resp = requests.post(
            API_BASE,
            headers={"Authorization": f"Bearer {key}"},
            json=body,
            timeout=300,
        )
    except requests.RequestException as exc:
        return {**row, "status": None, "error": f"{type(exc).__name__}: {exc}"[:300], "pass": False}
    row["status"] = resp.status_code
    row["seconds"] = round(time.time() - started, 1)
    try:
        data = resp.json()
    except ValueError:
        return {**row, "error": resp.text[:300], "pass": False}
    if resp.status_code != 200:
        return {**row, "error": json.dumps(data)[:400], "pass": False}
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    row["finish_reason"] = choice.get("finish_reason")
    row["usage"] = data.get("usage")
    row["raw_content"] = msg.get("content")
    row["has_reasoning"] = bool(msg.get("reasoning_content") or msg.get("reasoning"))
    row["tool_calls"] = bool(msg.get("tool_calls"))
    if shape == "tool_strict" and msg.get("tool_calls"):
        raw = msg["tool_calls"][0]["function"]["arguments"]
    else:
        raw = msg.get("content") or ""
    row["raw"] = raw[:1500]
    try:
        value = parse_structured_json(raw)
        response_model(contract).model_validate(value)
        row["pass"] = True
    except Exception as exc:  # noqa: BLE001 - recorded
        row["pass"] = False
        row["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
    return row


def load_inputs(run_dir: Path, uid: str) -> dict[str, list[dict]]:
    for line in (run_dir / "episodes.jsonl").read_text().splitlines():
        ep = json.loads(line)
        if ep["row"]["episode_uid"] == uid and ep["split"]:
            split = ep["split"]["split"]
            return {
                SUMMARY_MERGE_CONTRACT: build_summary_merge_messages(
                    part_summaries=split["summary_points"], agenda_text=""
                ),
                RANKING_CONTRACT: build_ranking_messages(split["pull_quotes"]),
            }
    raise SystemExit(f"no split result for {uid} in {run_dir}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run-dir", type=Path, required=True)
    ap.add_argument("--uid", default="000dc28916a078c5")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--interval", type=float, default=75.0)
    ap.add_argument("--thinking", nargs="+", default=["default", "disabled"])
    ap.add_argument(
        "--efforts", nargs="+", default=["-"], help="reasoning_effort values; - = unset"
    )
    ap.add_argument("--max-tokens", nargs="+", type=int, default=[4096])
    ap.add_argument("--contracts", nargs="+", default=[SUMMARY_MERGE_CONTRACT, RANKING_CONTRACT])
    ap.add_argument(
        "--shapes",
        nargs="+",
        default=["prompt_only", "json_object", "json_schema", "json_schema_strict", "tool_strict"],
    )
    args = ap.parse_args(argv)
    key = os.environ.get("BEATAPI_API_KEY", "")
    if not key:
        print("BEATAPI_API_KEY not set", file=sys.stderr)
        return 2
    ensure_merge_contracts()
    inputs = load_inputs(args.run_dir, args.uid)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    first = True
    with args.out.open("a", encoding="utf-8") as fh:
        for thinking in args.thinking:
            for effort in args.efforts:
                for max_tokens in args.max_tokens:
                    for shape in args.shapes:
                        for contract in args.contracts:
                            if not first:
                                time.sleep(args.interval)
                            first = False
                            row = run_cell(
                                shape,
                                contract,
                                inputs[contract],
                                thinking,
                                key,
                                None if effort == "-" else effort,
                                max_tokens,
                            )
                            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                            fh.flush()
                            print(
                                f"{thinking:9} eff={effort:5} max={max_tokens:6} {shape:19} "
                                f"{contract:22} {'PASS' if row['pass'] else 'FAIL'} "
                                f"{row.get('status')}",
                                flush=True,
                            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
