#!/usr/bin/env python3
"""Live arms for the moments-split dev round (review/68 sections 8.2, 8.3, 8.5).

One round, dev set only, one model, hard call cap. Direct provider calls through
``LiteLLMBackend`` (no Worker queue, so no production dispatch state is touched).

Arms per dev episode:
  U  fresh unsplit call (only if the whole episode fits the part budget)
  S  split: production window plan + live part calls + live summary-merge and
     ranking calls, merged in code exactly as the stage does.
Small episodes that fit are forced into ``--small-parts`` parts so the seam and
merge path are exercised.

Scoring: the mechanical scorer (section 8.2 a/b/c/e) of S against the stored
unsplit reference, and of U against the same reference (the noise floor: the
same model run twice differs by itself). Judge checks are not run here.

Writes ``<out>/scores.json`` and ``<out>/calls.jsonl`` (every call, success or not).
Run under: /usr/local/bin/citypods-env python3 scripts/run_moments_split_live.py
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from citypods.compute.base import InferenceJob, JobHandle, JobResult
from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig, LLMStructuredOutputError
from citypods.compute.llm_policy import estimate_tokens
from citypods.moments import (
    MOMENTS_CONTRACT,
    MOMENTS_OUTPUT_TOKEN_BUDGET,
    MOMENTS_SYSTEM_PROMPT,
    ensure_moment_contract,
    normalize_decision_candidate,
    normalize_quote_candidate,
    response_payload,
)
from citypods.moments_split import (
    DEFAULT_OVERLAP_S,
    RANKING_CONTRACT,
    SUMMARY_MERGE_CONTRACT,
    SUMMARY_MERGE_RETRY_LIMIT,
    PartAnswer,
    build_ranking_messages,
    build_split_part_messages,
    build_summary_merge_messages,
    build_summary_merge_retry_messages,
    chapter_segment_bounds,
    dedupe_pull_quotes,
    ensure_merge_contracts,
    merge_call_payload,
    merge_decisions,
    merge_summary_points,
    part_budget_tokens,
    plan_moment_windows,
    validate_ranking,
)
from citypods.moments_split_scorer import score_run

GOLDEN = Path("evals/moments-split/golden/episodes.json")
SETS = Path("evals/moments-split/sets.json")
OVERHEAD_TOKENS = 4_000


class CapExceeded(RuntimeError):
    pass


class Caller:
    """Counts every call against a hard cap and logs each one."""

    def __init__(
        self,
        model: str,
        cap: int,
        log_path: Path,
        *,
        mode: str = "direct",
        dispatch_timeout: float = 900.0,
        run_id: str = "",
        min_interval: float = 0.0,
        merge_thinking_off: bool = False,
        merge_max_tokens: int | None = None,
        merge_reasoning: str | None = None,
        max_output: int | None = None,
    ) -> None:
        self.max_output = max_output
        self.merge_thinking_off = merge_thinking_off
        self.merge_max_tokens = merge_max_tokens
        self.merge_reasoning = merge_reasoning
        self.min_interval = min_interval
        self._last_call_end = 0.0
        self.model = model
        self.cap = cap
        self.mode = mode
        self.dispatch_timeout = dispatch_timeout
        self.run_id = run_id or log_path.parent.name
        self.calls = 0
        self.failed = 0
        self.tokens_in = 0
        self.log = log_path.open("a", encoding="utf-8")
        cfg = replace(LLMBackendConfig.from_env(), model=model, mode=mode)
        storage = None
        if mode == "dispatch":
            from citypods.config import load_site_config
            from citypods.storage import make_storage

            site = load_site_config("config/site_config.yml")
            storage = make_storage(site, site.get("base_url", ""), log_path.parent / "storage")
        self.backend = LiteLLMBackend(cfg, storage=storage)

    def __call__(self, messages: list[dict[str, Any]], contract: str, max_tokens: int, tag: str):
        if self.mode == "dispatch":
            return self._once(messages, contract, max_tokens, tag)
        for attempt in range(3):
            try:
                return self._once(messages, contract, max_tokens, tag)
            except CapExceeded:
                raise
            except Exception as exc:  # noqa: BLE001
                if "RateLimit" not in str(exc) or attempt == 2:
                    raise
                time.sleep(45)

    def _once(self, messages, contract, max_tokens, tag):
        if self.calls >= self.cap:
            raise CapExceeded(f"call cap {self.cap} reached")
        wait = self._last_call_end + self.min_interval - time.monotonic()
        if self._last_call_end and wait > 0:
            time.sleep(wait)
        if self.max_output is not None:
            max_tokens = min(max_tokens, self.max_output)
        is_merge = bool(re.search(r"-M[SR]\d*$", tag))
        if is_merge and self.merge_max_tokens:
            max_tokens = self.merge_max_tokens
        if self.merge_reasoning:
            _set_model_reasoning(self.model, self.merge_reasoning if is_merge else None)
        if self.merge_thinking_off:
            _set_beatapi_request_params({"thinking": {"type": "disabled"}} if is_merge else None)
        self.calls += 1
        est = estimate_tokens(messages)
        self.tokens_in += est
        started = time.time()
        row: dict[str, Any] = {"n": self.calls, "tag": tag, "model": self.model, "est_in": est}
        try:
            outcome = self.backend.run_inference(
                InferenceJob(
                    task="moment-extraction",
                    inputs={
                        "messages": messages,
                        "structured_output": contract,
                        "max_tokens": max_tokens,
                    },
                    recipe_hash=f"live-eval-{self.run_id}-{tag}",
                )
            )
            if isinstance(outcome, JobHandle):
                deadline = time.monotonic() + self.dispatch_timeout
                result: JobResult | None = None
                while time.monotonic() < deadline:
                    result = self.backend.reconcile(outcome)
                    if result is not None:
                        break
                    time.sleep(5)
                if result is None:
                    raise TimeoutError(
                        f"dispatch job {outcome.ref} timed out after {self.dispatch_timeout}s"
                    )
                outcome = result
            if not isinstance(outcome, JobResult):
                raise RuntimeError(f"non-result outcome {type(outcome).__name__}")
            row["ok"] = True
            if isinstance(outcome.output, dict):
                row["usage"] = outcome.output.get("usage")
                choices = outcome.output.get("choices") or [{}]
                row["finish_reason"] = choices[0].get("finish_reason")
            return outcome.output
        except Exception as exc:  # noqa: BLE001 - logged, counted, surfaced by caller
            self.failed += 1
            row["ok"] = False
            row["error"] = f"{type(exc).__name__}: {str(exc)[:300]}"
            diag = getattr(exc, "diagnostic", None)
            if diag:
                row["diagnostic"] = json.dumps(diag, default=str)[:600]
            raise
        finally:
            self._last_call_end = time.monotonic()
            row["seconds"] = round(time.time() - started, 1)
            self.log.write(json.dumps(row) + "\n")
            self.log.flush()


def _openai_compat_beatapi_routes() -> None:
    """In-process only: BeatAPI's ``beatapi/<model>`` direct_model is not a LiteLLM provider.

    It is OpenAI-compatible (``api_base`` + key are injected by the backend), so address it as
    ``openai/<upstream_model>`` the way the OrcaRouter routes are. Catalog files are untouched.
    """
    from dataclasses import replace as _replace

    from citypods.compute import llm_policy

    for rid, route in list(llm_policy.ROUTE_REGISTRY.items()):
        if route.provider.startswith("beatapi") and (route.direct_model or "").startswith(
            "beatapi"
        ):
            llm_policy.ROUTE_REGISTRY[rid] = _replace(
                route, direct_model=f"openai/{route.upstream_model}"
            )
    for model, routes in list(llm_policy.ROUTE_CANDIDATES.items()):
        llm_policy.ROUTE_CANDIDATES[model] = tuple(
            llm_policy.ROUTE_REGISTRY.get(r.route_id, r) for r in routes
        )


def _set_beatapi_request_params(params: dict[str, Any] | None) -> None:
    """In-process only: set (or clear) the extra request body on BeatAPI routes."""
    from dataclasses import replace as _replace

    from citypods.compute import llm_policy

    raw = json.dumps(params) if params else ""
    for rid, route in list(llm_policy.ROUTE_REGISTRY.items()):
        if route.provider.startswith("beatapi"):
            llm_policy.ROUTE_REGISTRY[rid] = _replace(route, request_params_json=raw)
    for model, routes in list(llm_policy.ROUTE_CANDIDATES.items()):
        llm_policy.ROUTE_CANDIDATES[model] = tuple(
            llm_policy.ROUTE_REGISTRY.get(r.route_id, r) for r in routes
        )


def _set_model_reasoning(model: str, level: str | None) -> None:
    """In-process only: send the route's own ``reasoning_controls[level]`` for this model.

    ``run_inference`` refuses an explicit ``reasoning_level`` (that is ``run_immediate``), so the
    runner sets the same request params the Worker sends for that level; ``None`` clears them.
    """
    from citypods.compute import llm_policy

    target = llm_policy.canonical_model(model)
    for rid, route in list(llm_policy.ROUTE_REGISTRY.items()):
        if llm_policy.canonical_model(route.model) != target:
            continue
        params = llm_policy.route_reasoning_controls(route, level) if level else {}
        llm_policy.ROUTE_REGISTRY[rid] = replace(
            route, request_params_json=json.dumps(params) if params else ""
        )
    for key, routes in list(llm_policy.ROUTE_CANDIDATES.items()):
        llm_policy.ROUTE_CANDIDATES[key] = tuple(
            llm_policy.ROUTE_REGISTRY.get(r.route_id, r) for r in routes
        )


def _normalize_payload(payload, segments, uid, model):
    quotes = []
    for raw in payload.get("pull_quotes", []):
        if isinstance(raw, dict):
            n = normalize_quote_candidate(
                raw,
                episode_uid=uid,
                provider_model=model,
                recipe="live-eval",
                meeting_family="default",
                transcript_segments=list(segments),
                transcript_words=None,
            )
            if n:
                quotes.append(n)
    decisions = [
        n
        for raw in payload.get("decisions", [])
        if isinstance(raw, dict)
        if (
            n := normalize_decision_candidate(
                raw,
                provider_model=model,
                transcript_segments=list(segments),
                transcript_words=None,
            )
        )
        is not None
    ]
    return quotes, decisions


def run_unsplit(call: Caller, ep: dict) -> dict:
    segments = ep["segments"]
    text = " ".join(str(r.get("text") or "") for r in segments)
    messages = [
        {"role": "system", "content": MOMENTS_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": json.dumps(
                {
                    "scope": "moments",
                    "chapters": ep["chapters"],
                    "transcript": text,
                    "agenda_text": ep.get("agenda_text") or "",
                },
                ensure_ascii=False,
            ),
        },
    ]
    out = call(messages, MOMENTS_CONTRACT, MOMENTS_OUTPUT_TOKEN_BUDGET, f"{ep['episode_uid']}-U")
    payload = response_payload(out)
    quotes, decisions = _normalize_payload(payload, segments, ep["episode_uid"], call.model)
    return {
        "episode_summary": payload.get("episode_summary", ""),
        "summary_points": payload.get("summary_points", []),
        "pull_quotes": quotes,
        "decisions": decisions,
    }


def run_split(call: Caller, ep: dict, budget: int, overlap_s: float, fixed_parts: int | None):
    uid, segments, chapters = ep["episode_uid"], ep["segments"], ep["chapters"]
    agenda = ep.get("agenda_text") or ""
    windows = plan_moment_windows(
        chapters,
        segments,
        budget=budget,
        overhead_tokens=OVERHEAD_TOKENS,
        overlap_s=overlap_s,
        fixed_parts=fixed_parts,
    )
    answers: list[PartAnswer] = []
    for window in windows:
        part_segments = segments[window.seg_first : window.seg_last]
        text = " ".join(str(r.get("text") or "") for r in part_segments)
        messages = build_split_part_messages(
            window, chapter_rows=chapters, transcript_text=text, agenda_text=agenda
        )
        out = call(messages, MOMENTS_CONTRACT, MOMENTS_OUTPUT_TOKEN_BUDGET, f"{uid}-S{window.part}")
        payload = response_payload(out)
        required = {str(r.get("chapter_id")) for r in chapters[window.first : window.last]}
        by_ch = {
            str(r.get("chapter_id")): r
            for r in payload.get("summary_points", [])
            if isinstance(r, dict)
        }
        if required and not required <= set(by_ch):
            return {"error": "summary-chapter-coverage", "window": window.part}
        points = tuple(
            {
                "chapter_id": r["chapter_id"],
                "text": r["text"],
                "confidence": r.get("confidence", 0.0),
            }
            for r in by_ch.values()
        )
        quotes, decisions = _normalize_payload(payload, segments, uid, call.model)
        answers.append(
            PartAnswer(
                window=window,
                payload=payload,
                summary_points=points,
                pull_quotes=tuple(quotes),
                decisions=tuple(decisions),
                recipe_hash=f"live-eval-{uid}-S{window.part}",
                model=call.model,
            )
        )
    order = [str(r.get("chapter_id")) for r in chapters]
    summary_points = merge_summary_points(
        answers,
        chapter_order=order,
        chapter_segment_bounds=chapter_segment_bounds(chapters, segments),
    )
    deduped = dedupe_pull_quotes([q for a in answers for q in a.pull_quotes], list(segments))
    episode_summary = ""
    final_quotes = deduped[:10]
    if len(windows) > 1:
        summary_messages = build_summary_merge_messages(
            part_summaries=[dict(p) for p in summary_points], agenda_text=agenda
        )
        episode_summary = None
        for attempt in range(SUMMARY_MERGE_RETRY_LIMIT + 1):
            try:
                out = call(
                    summary_messages, SUMMARY_MERGE_CONTRACT, 4096, f"{uid}-MS{attempt or ''}"
                )
                episode_summary = merge_call_payload(out, SUMMARY_MERGE_CONTRACT)["summary_text"]
                break
            except CapExceeded:
                raise
            except (ValueError, LLMStructuredOutputError):
                if attempt >= SUMMARY_MERGE_RETRY_LIMIT:
                    raise
                summary_messages = build_summary_merge_retry_messages(summary_messages)
        if deduped:
            out = call(build_ranking_messages(deduped), RANKING_CONTRACT, 4096, f"{uid}-MR")
            ids = merge_call_payload(out, RANKING_CONTRACT)["ranked_quote_ids"]
            final_quotes = validate_ranking(ids, deduped)
    return {
        "episode_summary": episode_summary,
        "summary_points": summary_points,
        "pull_quotes": final_quotes,
        "decisions": merge_decisions(answers, list(segments)),
        "windows": len(windows),
        "cuts": [window.start for window in windows[1:]],
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="zai/glm-5.3-flash")
    ap.add_argument("--cap", type=int, default=200)
    ap.add_argument("--out", type=Path, default=Path("evals/moments-split/runs/round1-dev"))
    ap.add_argument("--overlap-s", type=float, default=DEFAULT_OVERLAP_S)
    ap.add_argument("--small-parts", type=int, default=3)
    ap.add_argument("--budget", type=int, default=None, help="Part budget tokens (override)")
    ap.add_argument("--skip-unsplit", action="store_true")
    ap.add_argument(
        "--compare-summary",
        action="store_true",
        help="With the unsplit arm: keep episode_summary and add a summary-merge of its points",
    )
    ap.add_argument("--unsplit-only", action="store_true", help="Only the fresh unsplit arm")
    ap.add_argument("--parts", default="", help="uid:N,... forced part count per meeting")
    ap.add_argument("--uids", default=None, help="Comma list of dev episode uids to run")
    ap.add_argument("--limit", type=int, default=None, help="Only the first N dev episodes (smoke)")
    ap.add_argument("--mode", choices=("direct", "dispatch"), default="direct")
    ap.add_argument("--dispatch-timeout", type=float, default=900.0)
    ap.add_argument(
        "--beatapi-openai-compat",
        action="store_true",
        help="Address BeatAPI routes as openai/<upstream_model> (in-process override)",
    )
    ap.add_argument(
        "--merge-max-tokens",
        type=int,
        default=None,
        help="Override max_tokens for merge calls (production uses route_max; reasoning models "
        "spend a 4,096 cap entirely on reasoning)",
    )
    ap.add_argument(
        "--merge-reasoning",
        default=None,
        help="reasoning level (e.g. low) sent on summary-merge / ranking calls only",
    )
    ap.add_argument(
        "--merge-thinking-off",
        action="store_true",
        help="Send thinking disabled on BeatAPI summary-merge / ranking calls only",
    )
    ap.add_argument(
        "--max-output",
        type=int,
        default=None,
        help="Clamp max_tokens to the route output cap (can truncate output; note in results)",
    )
    ap.add_argument(
        "--min-interval",
        type=float,
        default=0.0,
        help="Seconds to wait after each call finishes before the next starts (avoids 429s)",
    )
    args = ap.parse_args()
    if args.beatapi_openai_compat:
        _openai_compat_beatapi_routes()

    ensure_moment_contract()
    ensure_merge_contracts()
    sets = json.loads(SETS.read_text())
    dev = set(sets["dev"])
    eps = [e for e in json.loads(GOLDEN.read_text()) if e["episode_uid"] in dev]
    eps.sort(key=lambda e: sum(len(str(r.get("text") or "")) for r in e["segments"]))
    if args.uids:
        wanted = set(args.uids.split(","))
        eps = [e for e in eps if e["episode_uid"] in wanted]
    if args.limit:
        eps = eps[: args.limit]
    parts_override = {k: int(v) for k, v in (x.split(":") for x in args.parts.split(",") if x)}
    args.out.mkdir(parents=True, exist_ok=True)
    call = Caller(
        args.model,
        args.cap,
        args.out / "calls.jsonl",
        mode=args.mode,
        dispatch_timeout=args.dispatch_timeout,
        min_interval=args.min_interval,
        max_output=args.max_output,
        merge_thinking_off=args.merge_thinking_off,
        merge_max_tokens=args.merge_max_tokens,
        merge_reasoning=args.merge_reasoning,
    )
    budget = args.budget or part_budget_tokens((args.model,)) or 90_000

    results: list[dict[str, Any]] = []
    scored_split: list[dict[str, Any]] = []
    scored_unsplit: list[dict[str, Any]] = []
    try:
        for ep in eps:
            uid = ep["episode_uid"]
            tokens = (
                ep.get("chars4") or sum(len(str(r.get("text") or "")) for r in ep["segments"]) // 4
            )
            fits = tokens + OVERHEAD_TOKENS < budget
            row: dict[str, Any] = {"episode_uid": uid, "est_tokens": tokens, "fits_unsplit": fits}
            ref = ep.get("unsplit") or {}
            chapter_ids = [str(c.get("chapter_id")) for c in ep["chapters"]]
            try:
                if args.unsplit_only:
                    raise StopIteration
                split = run_split(
                    call,
                    ep,
                    budget,
                    args.overlap_s,
                    parts_override.get(uid)
                    or (
                        min(args.small_parts, len(ep["chapters"]))
                        if fits and len(ep["chapters"]) > 1
                        else None
                    ),
                )
                row["split_windows"] = split.get("windows")
                row["split_error"] = split.get("error")
                if "error" not in split and ref:
                    scored_split.append(
                        {
                            "episode_uid": uid,
                            "unsplit": ref,
                            "split": split,
                            "segments": ep["segments"],
                            "chapter_ids": chapter_ids,
                            "cuts": split.get("cuts"),
                        }
                    )
                row["split_output"] = (
                    {k: split.get(k) for k in ("episode_summary", "pull_quotes", "decisions")}
                    if "error" not in split
                    else None
                )
            except StopIteration:
                pass
            except CapExceeded:
                raise
            except Exception as exc:  # noqa: BLE001
                row["split_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            if (fits or args.unsplit_only) and not args.skip_unsplit:
                try:
                    fresh = run_unsplit(call, ep)
                    row["unsplit_output"] = {
                        "episode_summary": fresh["episode_summary"],
                        "summary_points": fresh["summary_points"],
                        "pull_quotes": fresh["pull_quotes"],
                        "decisions": fresh["decisions"],
                    }
                    if args.compare_summary and fresh["summary_points"]:
                        merged = call(
                            build_summary_merge_messages(
                                part_summaries=[dict(p) for p in fresh["summary_points"]],
                                agenda_text="",
                            ),
                            SUMMARY_MERGE_CONTRACT,
                            4096,
                            f"{uid}-MS",
                        )
                        row["unsplit_output"]["points_summary"] = merge_call_payload(
                            merged, SUMMARY_MERGE_CONTRACT
                        )["summary_text"]
                    if ref:
                        scored_unsplit.append(
                            {
                                "episode_uid": uid,
                                "unsplit": ref,
                                "split": fresh,
                                "segments": ep["segments"],
                                "chapter_ids": chapter_ids,
                            }
                        )
                except CapExceeded:
                    raise
                except Exception as exc:  # noqa: BLE001
                    row["unsplit_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            row["has_reference"] = bool(ref)
            results.append(row)
            with (args.out / "episodes.jsonl").open("a", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "row": row,
                            "split": scored_split[-1]
                            if scored_split and scored_split[-1]["episode_uid"] == uid
                            else None,
                            "fresh": scored_unsplit[-1]
                            if scored_unsplit and scored_unsplit[-1]["episode_uid"] == uid
                            else None,
                        },
                        default=str,
                    )
                    + "\n"
                )
            print(f"{uid} done calls={call.calls}", flush=True)
    except CapExceeded as exc:
        print(f"STOPPED: {exc}", flush=True)

    report = {
        "set_hash": sets.get("set_hash"),
        "model": args.model,
        "overlap_s": args.overlap_s,
        "part_budget": budget,
        "small_parts": args.small_parts,
        "calls": call.calls,
        "failed_calls": call.failed,
        "est_input_tokens": call.tokens_in,
        "split_vs_stored": score_run(scored_split) if scored_split else None,
        "fresh_unsplit_vs_stored": score_run(scored_unsplit) if scored_unsplit else None,
        "episodes": results,
    }
    (args.out / "scores.json").write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps({k: report[k] for k in ("calls", "failed_calls", "est_input_tokens")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
