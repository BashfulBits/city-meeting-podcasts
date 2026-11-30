#!/usr/bin/env python3
"""Run the review/65 section 8 split-vs-unsplit evaluation (LIVE: makes MiniMax calls).

One documented command, run by a human who holds the dispatch/provider credentials::

    python evals/chapter-locator/manual-review-v2/run_split_arms.py --execute

Without ``--execute`` it is a dry run: it prints the call plan and budget and sends nothing.

Budget (review/65 section 8; the maintainer approved about 60 to 72 MiniMax calls on 2026-11-29):
12 meetings x (U 1 + S2 2 + S3 3 parts) = 72 base calls. U is re-run because the 2026-11-11 run
kept only aggregates, not per-meeting anchors. ``--max-calls`` is a HARD cap on every provider
call including repairs (default 84 = 72 base + 12 repair margin); the run stops when it is hit.
``--arms`` may drop an arm (S2 alone is 24 calls); the optional S2-600 arm adds 24 and is off by
default. At most one repair resubmit per part, as the doc allows.

Safety: the route is paused and drained first (``--pause-scope route``, resumed on exit), every
call reserves against the route (1 RPM, one call at a time, 65 s minimum gap), and the run
aborts after ``--max-consecutive-errors`` (default 3) provider errors in a row instead of looping.
Keys are read from the environment by the provider layer and are never printed or written.

Resume: every part's raw response is saved under ``<out-dir>/parts/<arm>/<uid>/part-<k>.json`` as
it arrives. Re-running with the same ``--out-dir`` reuses every saved valid response and spends no
call on it; only missing or invalid parts are (re)sent, still counted against ``--max-calls``
(calls already made in earlier runs are counted from ``calls.jsonl``).

Outputs (default ``evals/chapter-locator/results/<date>-locator-split-eval/``, committed so the
report is reproducible): ``parts/`` raw model responses (request text is not stored, only its
sha256), ``calls.jsonl`` (one row per provider call), ``frozen-results.json`` (gold plus per-arm
merged answers, the input of ``scripts/eval_locator_split.py --results``), ``scores.json`` and
``report.md`` (section 8 pass bar). Gold is ``truth_start_seconds`` and ``bundle_agenda_indices``
from the human labels in ``scores.json`` of this directory.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT))

from citypods.chapter_locator import LocatorUnit, validate_locator_response_partial  # noqa: E402
from scripts import eval_locator_split as ev  # noqa: E402

MODEL = "minimaxai/minimax-m3.1-flash"
COHORT_FILE = (
    ROOT / "evals/chapter-locator/results/2026-11-11-manual-review-v2-long-context-overflow-"
    "candidates.json"
)
DEFAULT_ARMS = ("U", "S2", "S3")
BASE_CALLS_PER_MEETING = {"U": 1, "S2": 2, "S3": 3, "S2-600": 2}
DEFAULT_MAX_CALLS = 84
MIN_GAP_SECONDS = 65.0
REPAIR = (
    "Repair the previous locator response to satisfy the supplied JSON schema. Use only "
    "supplied agenda indexes and transcript unit IDs; ensure each agenda item and unit appears "
    "at most once. Return JSON only."
)


class BudgetExhausted(RuntimeError):
    pass


class TooManyErrors(RuntimeError):
    pass


def base_call_count(uids: Sequence[str], arms: Sequence[str]) -> int:
    return len(uids) * sum(BASE_CALLS_PER_MEETING[arm] for arm in arms)


def build_gold(packet: Mapping[str, Any], scores: Mapping[str, Any]) -> dict[str, dict[int, float]]:
    """Human-labelled item starts per meeting; unscorable/excluded cases carry no truth time."""
    gold: dict[str, dict[int, float]] = {}
    for case in packet["cases"]:
        label = scores.get(case["case_id"]) or {}
        truth = label.get("truth_start_seconds")
        indices = label.get("bundle_agenda_indices") or []
        if truth is None:
            continue
        uid = str(case["source_episode_key"])
        for index in indices:
            current = gold.setdefault(uid, {}).get(int(index))
            if current is None or truth < current:  # an item's first discussion
                gold[uid][int(index)] = float(truth)
    return gold


class PartStore:
    """On-disk raw responses and the call ledger; this is what makes a run resumable."""

    def __init__(self, out_dir: Path) -> None:
        self.dir = out_dir
        self.ledger = out_dir / "calls.jsonl"
        out_dir.mkdir(parents=True, exist_ok=True)

    def path(self, arm: str, uid: str, part: int) -> Path:
        return self.dir / "parts" / arm / uid / f"part-{part}.json"

    def load(self, arm: str, uid: str, part: int) -> dict[str, Any] | None:
        path = self.path(arm, uid, part)
        return json.loads(path.read_text()) if path.exists() else None

    def save(self, arm: str, uid: str, part: int, row: Mapping[str, Any]) -> None:
        path = self.path(arm, uid, part)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(row, indent=1, sort_keys=True) + "\n")

    def calls_made(self) -> int:
        if not self.ledger.exists():
            return 0
        return sum(1 for line in self.ledger.read_text().splitlines() if line.strip())

    def log_call(self, row: Mapping[str, Any]) -> None:
        with self.ledger.open("a") as handle:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


class Budget:
    def __init__(self, store: PartStore, max_calls: int, max_consecutive_errors: int) -> None:
        self.store, self.max_calls = store, max_calls
        self.max_errors, self.errors = max_consecutive_errors, 0

    def check(self) -> None:
        if self.store.calls_made() >= self.max_calls:
            raise BudgetExhausted(f"call budget of {self.max_calls} reached; rerun to resume")
        if self.errors >= self.max_errors:
            raise TooManyErrors(f"{self.errors} consecutive provider errors; stopping")


# call(messages) -> (content, usage-or-None); raises on provider failure.
CallFn = Callable[[Sequence[dict[str, str]]], tuple[str, Any]]


def obtain_part(
    *,
    store: PartStore,
    budget: Budget,
    call: CallFn,
    arm: str,
    uid: str,
    part: int,
    messages: Sequence[dict[str, str]],
    agenda_count: int,
    part_units: Sequence[LocatorUnit],
) -> str | None:
    """A valid response text for one part, reusing a saved one; else call (plus one repair)."""
    saved = store.load(arm, uid, part)
    if saved and saved.get("valid"):
        return saved["content"]
    request_sha = hashlib.sha256(json.dumps(list(messages), sort_keys=True).encode()).hexdigest()
    working = list(messages)
    row: dict[str, Any] = {"arm": arm, "uid": uid, "part": part, "request_sha256": request_sha}
    for attempt in (1, 2):
        budget.check()
        started = time.monotonic()
        try:
            content, usage = call(working)
        except (BudgetExhausted, TooManyErrors):
            raise
        except Exception as exc:  # noqa: BLE001 -- provider failures are counted, never looped
            budget.errors += 1
            store.log_call(
                {**row, "attempt": attempt, "error": f"{type(exc).__name__}: {exc}"[:500]}
            )
            row.update(valid=False, error=f"{type(exc).__name__}: {exc}"[:500])
            store.save(arm, uid, part, row)
            return None
        budget.errors = 0
        store.log_call(
            {
                **row,
                "attempt": attempt,
                "elapsed_s": round(time.monotonic() - started, 1),
                "usage": usage,
            }
        )
        try:
            validate_locator_response_partial(
                content, agenda_item_count=agenda_count, units=part_units
            )
        except ValueError as exc:
            row.update(
                valid=False, content=content, error=f"ValueError: {exc}"[:300], attempts=attempt
            )
            store.save(arm, uid, part, row)
            if attempt == 1:
                working = [
                    *messages,
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": REPAIR},
                ]
            continue
        row.update(valid=True, content=content, error=None, attempts=attempt)
        store.save(arm, uid, part, row)
        return content
    return None


def run_meeting_arm(*, store, budget, call, arm, uid, agenda, units) -> ev.ArmMeeting:
    requests = ev.arm_requests(agenda, units, arm)
    responses: list[str | None] = []
    for window, messages in requests:
        responses.append(
            obtain_part(
                store=store,
                budget=budget,
                call=call,
                arm=arm,
                uid=uid,
                part=window.part,
                messages=messages,
                agenda_count=len(agenda),
                part_units=window.units(units),
            )
        )
    return ev.merge_arm_responses(len(agenda), units, [w for w, _ in requests], responses)


def frozen_payload(gold, arms: Mapping[str, Mapping[str, ev.ArmMeeting]]) -> dict[str, Any]:
    return {
        "gold": {m: {str(i): s for i, s in t.items()} for m, t in gold.items()},
        "arms": {
            arm: {
                m: {
                    "valid": r.valid,
                    "anchors": {str(i): s for i, s in r.anchors.items()},
                    "parts": [
                        {**p, "anchors": {str(i): s for i, s in p["anchors"].items()}}
                        for p in r.parts
                    ],
                    "cuts": list(r.cuts),
                }
                for m, r in meetings.items()
            }
            for arm, meetings in arms.items()
        },
    }


def write_report(out_dir: Path, gold, arms) -> str:
    frozen = frozen_payload(gold, arms)
    (out_dir / "frozen-results.json").write_text(json.dumps(frozen, indent=1, sort_keys=True))
    result = ev.score(frozen)
    (out_dir / "scores.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    report = ev.render_report(result)
    (out_dir / "report.md").write_text(report)
    return report


def live_call(route, model: str, pause, pause_client):  # pragma: no cover - needs credentials
    """The provider call, built the same way as ``run_model_arm.py`` (direct, route-paused)."""
    import litellm
    from evals_run_model_arm import MAX_OUTPUT_TOKENS, TIMEOUT_SECONDS, response_dict

    from citypods.chapter_locator import LOCATOR_CONTRACT, ensure_locator_contract
    from citypods.compute.base import InferenceJob
    from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
    from citypods.compute.structured_shaping import shape_for_route

    backend = LiteLLMBackend(
        LLMBackendConfig(model=model, mode="direct", direct_timeout_seconds=TIMEOUT_SECONDS)
    )
    response_model = ensure_locator_contract()
    last = {"t": 0.0}

    def call(messages):
        shaped, response_format = shape_for_route(
            list(messages),
            name=response_model.__name__,
            schema=response_model.model_json_schema(),
            route=route,
        )
        wait = MIN_GAP_SECONDS - (time.monotonic() - last["t"]) if last["t"] else 0
        if wait > 0:
            time.sleep(wait)
        pause.renew()
        pause_client.reserve(route.route_id, 1)
        last["t"] = time.monotonic()
        job = InferenceJob(
            task="agenda-chapter-locate",
            inputs={
                "messages": shaped,
                "structured_output": LOCATOR_CONTRACT,
                "max_tokens": MAX_OUTPUT_TOKENS[model],
                "timeout": TIMEOUT_SECONDS,
            },
            recipe_hash=hashlib.sha256(json.dumps(shaped, sort_keys=True).encode()).hexdigest(),
        )
        options = backend._provider_options(
            job, route.direct_model, route=route, direct=True, messages=shaped
        )
        options.update(max_tokens=MAX_OUTPUT_TOKENS[model], timeout=TIMEOUT_SECONDS, num_retries=0)
        if response_format is not None:
            options["response_format"] = response_format
        raw = response_dict(litellm.completion(messages=shaped, **options))
        content = ((raw.get("choices") or [{}])[0].get("message") or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("empty response content")
        return content, raw.get("usage")

    return call


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - needs credentials
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--execute", action="store_true", help="make the live calls")
    parser.add_argument("--arms", default=",".join(DEFAULT_ARMS))
    parser.add_argument("--uid", action="append", help="default: the 12-meeting cohort")
    parser.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS)
    parser.add_argument("--max-consecutive-errors", type=int, default=3)
    parser.add_argument("--route-id")
    parser.add_argument("--out-dir", type=Path)
    args = parser.parse_args(argv)

    arms = [a for a in args.arms.split(",") if a]
    if "U" not in arms or any(a not in ev.ARMS for a in arms):
        parser.error("arms must be from U,S2,S3,S2-600 and include U")
    cohort = json.loads(COHORT_FILE.read_text())["cohort"]["meeting_uids"]
    uids = sorted(args.uid or cohort)
    out_dir = args.out_dir or (
        ROOT / "evals/chapter-locator/results" / f"{datetime.now(UTC):%Y-%m-%d}-locator-split-eval"
    )
    base = base_call_count(uids, arms)
    print(
        json.dumps(
            {
                "meetings": len(uids),
                "arms": arms,
                "base_calls": base,
                "max_calls": args.max_calls,
                "out_dir": str(out_dir),
                "execute": args.execute,
            }
        )
    )
    if not args.execute:
        print("dry run: no provider call made (pass --execute to run)")
        return 0
    return _execute(args, arms, uids, out_dir)


def _execute(args, arms, uids, out_dir) -> int:  # pragma: no cover - needs credentials
    import importlib.util

    from citypods.compute.llm_dispatch_pause import DispatchPauseClient, Selection, paused
    from citypods.compute.llm_policy import ROUTE_CANDIDATES, canonical_model
    from citypods.http import make_session

    spec = importlib.util.spec_from_file_location("evals_run_model_arm", HERE / "run_model_arm.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["evals_run_model_arm"] = module
    spec.loader.exec_module(module)

    routes = ROUTE_CANDIDATES[canonical_model(MODEL)]
    route = (
        next((r for r in routes if r.route_id == args.route_id), None)
        if args.route_id
        else routes[0]
    )
    if route is None:
        raise ValueError(f"route {args.route_id!r} is not configured for {MODEL}")
    packet = json.loads((HERE / "packet.json").read_text())
    gold = build_gold(packet, json.loads((HERE / "scores.json").read_text()))
    rows = module.manifest_rows(set(uids))
    session = make_session()
    store = PartStore(out_dir)
    budget = Budget(store, args.max_calls, args.max_consecutive_errors)
    results: dict[str, dict[str, ev.ArmMeeting]] = {arm: {} for arm in arms}
    pause_client = DispatchPauseClient()
    try:
        with paused(
            Selection("route", route.route_id),
            seconds=3600,
            drain_timeout=1800,
            poll_interval=10,
            reason="locator split evaluation (review/65 s8)",
            client=pause_client,
        ) as pause:
            if not pause.drained:
                raise RuntimeError("route did not drain; refusing model calls")
            call = live_call(route, MODEL, pause, pause_client)
            for uid in uids:
                row = rows[uid]
                from citypods.chapter_locator import build_locator_units
                from scripts.research.agenda_chapters.build_locator_packets import _agenda_items
                from scripts.research.agenda_chapters.train_transition_scorer import (
                    _artifact_bytes,
                )

                agenda = _agenda_items(row, next(iter(row["generated_agenda"])))
                words, vtt, _, _ = _artifact_bytes(session, row, cache_dir=module.CACHE)
                units, _ = build_locator_units(words_data=words, vtt_data=vtt)
                for arm in arms:
                    results[arm][uid] = run_meeting_arm(
                        store=store,
                        budget=budget,
                        call=call,
                        arm=arm,
                        uid=uid,
                        agenda=agenda,
                        units=units,
                    )
    except (BudgetExhausted, TooManyErrors) as stop:
        print(f"STOPPED: {stop}. Partial results are saved; rerun the same command to resume.")
        return 2
    print(write_report(out_dir, {u: gold.get(u, {}) for u in uids}, results))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
