#!/usr/bin/env python3
"""Run the production chapter-locator split on real over-cap meetings (review/65 section 15).

These meetings are above the route cap, so no single call exists as a baseline for them; they also
carry no gold labels, so their result is scored by hand against the provider chapters that are
published on the record. The script is the production path with no experiment-only step:

1. build the same locator packet the producer builds and measure it (``estimate_tokens``);
2. cut it with :func:`plan_split_windows` at ``part_budget(cap)`` (the scored ceiling);
3. send each part with :func:`build_split_part_request` on the production route for its size;
4. validate each part tolerantly against its own window;
5. merge with :func:`merge_part_anchors`.

``--mode single`` sends the whole packet in one call when it fits the route cap, which is what
production does today for a large meeting that is not over cap. Raw replies are kept next to the
parsed anchors so the scoring sheet can quote them.

Usage::

    python evals/chapter-locator/manual-review-v2/run_oversize_split.py \
        --uid 56450832da0ac0fe --mode both \
        --state-dir /tmp/citypods-state --cdn-base-url https://audio.citymeetings.fyi
"""

from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import litellm

from citypods.chapter_locator import (
    _locator_messages,
    build_locator_units,
    ensure_locator_contract,
    locator_overflow_max_input_tokens,
    validate_locator_response,
)
from citypods.chapter_locator_split import (
    SplitWindow,
    agenda_overhead_tokens,
    build_split_part_request,
    merge_part_anchors,
    parse_part_anchors_tolerant,
    part_budget,
    plan_split_windows,
    split_recipe_part,
)
from citypods.compute.base import InferenceJob
from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
from citypods.compute.llm_dispatch_pause import DispatchPauseClient, Selection, paused
from citypods.compute.llm_policy import ROUTE_CANDIDATES, canonical_model, estimate_tokens
from citypods.compute.structured_shaping import shape_for_route
from citypods.http import make_session
from scripts import locator_split_recount as rec

TIMEOUT_SECONDS = 3600
MIN_GAP_SECONDS = 15.0


class PauseKeeper:
    """One provider pause per route, held for the whole run instead of one drain per call."""

    def __init__(self, client: DispatchPauseClient) -> None:
        self._held: dict[str, Any] = {}
        self._client = client

    def get(self, route):
        if route.route_id not in self._held:
            context = paused(
                Selection("route", route.route_id),
                seconds=3600,
                drain_timeout=1800,
                poll_interval=10,
                reason=f"locator split oversize {route.route_id}",
                client=self._client,
            )
            self._held[route.route_id] = (context, context.__enter__())
        return self._held[route.route_id][1]

    def close(self) -> None:
        for context, _pause in self._held.values():
            try:
                context.__exit__(None, None, None)
            except Exception:  # noqa: BLE001 -- a pause that already expired is fine
                pass
        self._held.clear()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def response_dict(response: Any) -> dict[str, Any]:
    if hasattr(response, "model_dump"):
        return response.model_dump(exclude_none=True)
    return json.loads(json.dumps(response, default=str))


def record_for(state_dir: Path, uid: str) -> dict[str, Any]:
    for found, record in rec.iter_records(state_dir):
        if found == uid:
            return dict(record)
    raise SystemExit(f"uid {uid} not found in {state_dir}")


def call(
    backend: LiteLLMBackend,
    route,
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    out_path: Path,
    pause,
    pause_client: DispatchPauseClient,
) -> dict[str, Any]:
    """One production-shaped call; returns the raw reply plus timing and usage."""
    schema = ensure_locator_contract().model_json_schema()
    shaped, response_format = shape_for_route(
        messages, name="LocatorResponse", schema=schema, route=route
    )
    recipe = hashlib.sha256(
        json.dumps({"messages": shaped, "route": route.route_id}, sort_keys=True).encode()
    ).hexdigest()
    job = InferenceJob(
        task="agenda-chapter-locate", inputs={"messages": shaped}, recipe_hash=recipe
    )
    options = backend._provider_options(
        job, route.direct_model, route=route, direct=True, messages=shaped
    )
    options["max_tokens"] = max_tokens
    options["timeout"] = TIMEOUT_SECONDS
    options["num_retries"] = 0
    if response_format is not None:
        options["response_format"] = response_format
    write_json(
        out_path / "request.json",
        {
            "messages": shaped,
            **{k: v for k, v in options.items() if k not in {"api_key", "extra_headers"}},
        },
    )
    pause.renew()
    pause_client.reserve(route.route_id, 1)
    started = time.monotonic()
    try:
        raw = litellm.completion(messages=shaped, **options)
        payload = response_dict(raw)
        write_json(out_path / "response.json", payload)
        choice = (payload.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content")
        return {
            "ok": isinstance(content, str) and bool(content.strip()),
            "content": content,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "usage": payload.get("usage"),
            "response_id": payload.get("id"),
            "finish_reason": choice.get("finish_reason"),
            "model": route.direct_model,
        }
    except Exception as exc:  # noqa: BLE001 -- one failed call must not abort the run
        return {
            "ok": False,
            "content": None,
            "elapsed_seconds": round(time.monotonic() - started, 3),
            "error": f"{type(exc).__name__}: {str(exc)[:800]}",
            "model": route.direct_model,
        }


def prepare(record: dict[str, Any], session, cdn: str, cache: Path):
    agenda = rec.agenda_items(record)
    transcript = record.get("transcript") or {}
    words = vtt = None
    if transcript.get("words_key"):
        words = rec.fetch_public(session, cdn, transcript["words_key"], cache)
    if not words and transcript.get("key"):
        vtt = rec.fetch_public(session, cdn, transcript["key"], cache)
    units, source = build_locator_units(words_data=words, vtt_data=vtt)
    return agenda, units, source


def provider_chapters(record: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for chapter in record.get("chapters") or []:
        rows.append(
            {
                "start": round(float(chapter.get("start") or 0.0), 1),
                "title": str(chapter.get("title") or ""),
            }
        )
    return sorted(rows, key=lambda row: row["start"])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--uid", action="append", required=True)
    parser.add_argument("--state-dir", type=Path, default=Path("/tmp/citypods-state"))
    parser.add_argument("--cdn-base-url", default="https://audio.citymeetings.fyi")
    parser.add_argument("--cache-dir", type=Path, default=Path("/tmp/recount-cache"))
    parser.add_argument("--mode", choices=("split", "single", "both"), default="split")
    parser.add_argument(
        "--dry-run", action="store_true", help="plan and write windows; make no model call"
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    cap = locator_overflow_max_input_tokens()
    budget = part_budget(cap)
    session = make_session()
    backend = LiteLLMBackend(
        LLMBackendConfig(
            model="deepseek/deepseek-v4-flash",
            mode="direct",
            direct_timeout_seconds=TIMEOUT_SECONDS,
        )
    )
    pause_client = DispatchPauseClient()
    keeper = PauseKeeper(pause_client)
    atexit.register(keeper.close)
    started_utc = datetime.now(UTC).isoformat()
    print(json.dumps({"cap": cap, "part_budget": budget}), flush=True)

    summaries = []
    for uid in args.uid:
        record = record_for(args.state_dir, uid)
        agenda, units, source = prepare(record, session, args.cdn_base_url, args.cache_dir)
        full_tokens = estimate_tokens(list(_locator_messages(agenda, units)))
        meeting_dir = args.out / uid
        write_json(
            meeting_dir / "meeting.json",
            {
                "uid": uid,
                "title": " ".join(str(record.get("title") or "").split()),
                "served_duration_seconds": record.get("served_duration_seconds"),
                "agenda_item_count": len(agenda),
                "unit_count": len(units),
                "unit_source": source,
                "input_estimate_tokens": full_tokens,
                "route_cap": cap,
                "part_budget": budget,
                "provider_chapters": provider_chapters(record),
                "agenda": [
                    {"index": item.index, "title": item.title, "display_ref": item.display_ref}
                    for item in agenda
                ],
            },
        )
        summary: dict[str, Any] = {"uid": uid, "input_estimate_tokens": full_tokens, "arms": {}}

        if args.mode in {"split", "both"}:
            windows = plan_split_windows(
                units, budget=budget, agenda_tokens=agenda_overhead_tokens(agenda, units)
            )
            write_json(
                meeting_dir / "split" / "windows.json",
                [
                    {
                        **split_recipe_part(window, part_budget_tokens=budget),
                        "units": [window.first, window.last],
                        "cut_before": window.cut_before,
                        "cut_after": window.cut_after,
                    }
                    for window in windows
                ],
            )
            print(
                json.dumps(
                    {
                        "uid": uid,
                        "parts": len(windows),
                        "windows": [
                            [round(w.start, 1), round(w.end, 1), w.last - w.first] for w in windows
                        ],
                    }
                ),
                flush=True,
            )
            if args.dry_run:
                summary["arms"]["split"] = {"planned_parts": len(windows), "dry_run": True}
                summaries.append(summary)
                continue
            parts: list[tuple[SplitWindow, list[Any]]] = []
            for window in windows:
                request = build_split_part_request(agenda, units, window)
                messages = [dict(message) for message in request.messages]
                route = ROUTE_CANDIDATES[canonical_model(request.model)][0]
                reply = call(
                    backend,
                    route,
                    messages,
                    max_tokens=request.max_output_tokens,
                    out_path=meeting_dir / "split" / f"part-{window.part}",
                    pause=keeper.get(route),
                    pause_client=pause_client,
                )
                parsed = None
                dropped: list[dict[str, Any]] = []
                error = reply.get("error")
                if reply.get("content"):
                    try:
                        parsed, dropped = parse_part_anchors_tolerant(
                            reply["content"],
                            agenda_item_count=len(agenda),
                            units=window.units(units),
                        )
                    except ValueError as exc:
                        error = f"ValueError: {exc}"
                anchors = list(parsed.anchors) if parsed else []
                write_json(
                    meeting_dir / "split" / f"part-{window.part}.json",
                    {
                        "part": window.part,
                        "parts": window.parts,
                        "start": window.start,
                        "end": window.end,
                        "model": reply.get("model"),
                        "input_estimate_tokens": request.input_tokens,
                        "elapsed_seconds": reply.get("elapsed_seconds"),
                        "usage": reply.get("usage"),
                        "error": error,
                        "dropped": dropped,
                        "anchors": [
                            {
                                "agenda_item_index": anchor.agenda_item_index,
                                "start_seconds": anchor.unit.start,
                                "unit_id": anchor.unit.id,
                                "title": agenda[anchor.agenda_item_index].title,
                                "transition_quote": anchor.transition_quote,
                                "confidence": anchor.confidence,
                            }
                            for anchor in anchors
                        ],
                    },
                )
                print(
                    json.dumps(
                        {
                            "uid": uid,
                            "part": window.part,
                            "ok": bool(reply.get("ok")),
                            "anchors": len(anchors),
                            "elapsed": reply.get("elapsed_seconds"),
                            "error": error,
                        }
                    ),
                    flush=True,
                )
                parts.append((window, anchors))
                if len(parts) < len(windows):
                    time.sleep(MIN_GAP_SECONDS)
            if len(parts) == len(windows):
                try:
                    merged = merge_part_anchors(parts, agenda_item_count=len(agenda), units=units)
                    write_json(
                        meeting_dir / "split" / "merged.json",
                        {
                            "anchors": [
                                {
                                    "agenda_item_index": anchor.agenda_item_index,
                                    "start_seconds": anchor.unit.start,
                                    "unit_id": anchor.unit.id,
                                    "title": agenda[anchor.agenda_item_index].title,
                                    "transition_quote": anchor.transition_quote,
                                    "confidence": anchor.confidence,
                                }
                                for anchor in merged.anchors
                            ],
                            "conflicts": [
                                {
                                    "agenda_item_index": c.agenda_item_index,
                                    "unit_id": c.unit_id,
                                    "part": c.part,
                                    "confidence": c.confidence,
                                    "reason": c.reason,
                                }
                                for c in merged.conflicts
                            ],
                        },
                    )
                    summary["arms"]["split"] = {
                        "parts": len(windows),
                        "valid_parts": sum(1 for _w, anchors in parts if anchors is not None),
                        "anchors": len(merged.anchors),
                        "conflicts": len(merged.conflicts),
                    }
                except ValueError as exc:
                    summary["arms"]["split"] = {"error": f"merge failed: {exc}"}
            else:
                summary["arms"]["split"] = {"error": "not every part produced a response"}

        if args.mode in {"single", "both"}:
            if args.dry_run:
                summary["arms"]["single"] = {
                    "dry_run": True,
                    "over_cap": full_tokens > cap,
                }
            elif full_tokens > cap:
                summary["arms"]["single"] = {"skipped": "packet is over the route cap"}
            else:
                from citypods.chapter_locator import build_production_locator_request

                request = build_production_locator_request(agenda, units)
                messages = [dict(message) for message in request.messages]
                route = ROUTE_CANDIDATES[canonical_model(request.model)][0]
                reply = call(
                    backend,
                    route,
                    messages,
                    max_tokens=request.max_output_tokens,
                    out_path=meeting_dir / "single",
                    pause=keeper.get(route),
                    pause_client=pause_client,
                )
                anchors = None
                error = reply.get("error")
                if reply.get("content"):
                    try:
                        anchors = list(
                            validate_locator_response(
                                reply["content"], agenda_item_count=len(agenda), units=units
                            )
                        )
                    except ValueError as exc:
                        error = f"ValueError: {exc}"
                write_json(
                    meeting_dir / "single" / "anchors.json",
                    {
                        "model": reply.get("model"),
                        "input_estimate_tokens": request.input_tokens,
                        "elapsed_seconds": reply.get("elapsed_seconds"),
                        "usage": reply.get("usage"),
                        "error": error,
                        "anchors": [
                            {
                                "agenda_item_index": anchor.agenda_item_index,
                                "start_seconds": anchor.unit.start,
                                "unit_id": anchor.unit.id,
                                "title": agenda[anchor.agenda_item_index].title,
                                "transition_quote": anchor.transition_quote,
                            }
                            for anchor in (anchors or [])
                        ],
                    },
                )
                summary["arms"]["single"] = {
                    "anchors": 0 if anchors is None else len(anchors),
                    "error": error,
                }
                print(json.dumps({"uid": uid, "single": summary["arms"]["single"]}), flush=True)

        summaries.append(summary)
        write_json(args.out / "run.json", {"started_utc": started_utc, "meetings": summaries})

    write_json(
        args.out / "run.json",
        {
            "started_utc": started_utc,
            "finished_utc": datetime.now(UTC).isoformat(),
            "cap": cap,
            "part_budget": budget,
            "meetings": summaries,
        },
    )
    print(json.dumps({"out": str(args.out), "meetings": len(summaries)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
