#!/usr/bin/env python3
"""Offline eval of the transcript-window title tier (GH#2859, review/62 §14.30 item 5).

The tier runs production code (``citypods.chapter_title_transcript``: excerpt, prompt, job
packing and validators) on chapters the agenda tier cannot title. Nothing here changes
production state, routes or pipeline versions.

``freeze`` samples cases from a pulled state directory into
``evals/chapter-titles/transcript-set.json`` (ids and chapter lists) and writes the transcript
excerpts to ``--excerpts`` (not committed: re-run ``freeze --refill`` to rebuild them).
``run`` calls the lane's model chain in turn: each model gets only the chapters every earlier one
failed. ``report`` prints acceptance, failure reasons, calls and tokens.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from citypods import chapter_title_transcript as tx  # noqa: E402
from citypods.provider_chapter_titles import POSITION_ONLY, clean_title  # noqa: E402

EVAL_DIR = REPO_ROOT / "evals" / "chapter-titles"
SET_PATH = EVAL_DIR / "transcript-set.json"


def _pool(state_dir: Path, agenda_dir: Path) -> list[dict]:
    """Chapters the tier would take (fallback or position-only), without a useful agenda window,
    with a stored transcript, on agendas under the old length cap."""
    from citypods.chapter_title_window import chapter_windows, window_text
    from citypods.records import record_to_episode
    from citypods.stages import _chapter_title_rows

    pool = []
    for path in sorted(state_dir.glob("sources/*/episodes.json")):
        for rec in json.loads(path.read_text("utf-8"))["episodes"].values():
            state = rec.get("provider_chapter_titles")
            if not isinstance(state, dict) or state.get("status") != "completed":
                continue
            fallbacks = set(state.get("provider_fallbacks") or ())
            titles = state.get("titles") or {}
            bad = fallbacks | {
                c
                for c, t in titles.items()
                if POSITION_ONLY.match(clean_title(str((t or {}).get("short") or "")))
            }
            ep = record_to_episode(rec)
            key = (rec.get("links") or {}).get("agenda_text_artifact_key")
            if not bad or not ep.transcript_key or not key:
                continue
            agenda_file = agenda_dir / hashlib.sha1(key.encode()).hexdigest()
            if not agenda_file.exists():
                continue
            text = agenda_file.read_text("utf-8", errors="replace")
            chapters, ids = _chapter_title_rows(ep)
            windows = chapter_windows(text, chapters)
            capped = len(text) >= 49_900
            for index, (cid, window) in enumerate(zip(ids, windows, strict=True)):
                if cid not in bad or capped or len(window_text(text, window)) >= 50:
                    continue
                cause = (
                    "short-agenda"
                    if len(text) < 2000
                    else "no-line"
                    if window["status"] == "absent"
                    else "thin-window"
                )
                pool.append(
                    {
                        "id": f"{ep.uid}:{index}",
                        "uid": ep.uid,
                        "source": path.parent.name,
                        "body": ep.body or "",
                        "published": str(ep.published)[:10],
                        "chapter_index": index,
                        "cause": cause,
                        "state_kind": "fallback" if cid in fallbacks else "position-only",
                        "transcript_key": ep.transcript_key,
                        "transcript_format": ep.transcript_format or "vtt",
                        "chapters": [
                            {k: c.get(k) for k in ("title", "start", "end")} for c in chapters
                        ],
                    }
                )
    return pool


def _storage():
    from citypods.config import load_site_config
    from citypods.storage import make_storage

    cfg = load_site_config(str(REPO_ROOT / "config" / "site_config.yml"))
    return make_storage(cfg, "", str(REPO_ROOT / ".citypods-eval-out"))


def _excerpts(cases: list[dict]) -> dict[str, list[str]]:
    from citypods.stages import _read_storage_bytes

    storage = _storage()
    out: dict[str, list[str]] = {}
    for case in cases:
        uid = case["uid"]
        if uid in out:
            continue
        raw = _read_storage_bytes(storage, case["transcript_key"]) or b""
        out[uid] = tx.chapter_transcript_windows(case["chapters"], raw, case["transcript_format"])
    return out


def freeze(args: argparse.Namespace) -> None:
    if args.refill:
        cases = json.loads(SET_PATH.read_text("utf-8"))["cases"]
        Path(args.excerpts).write_text(json.dumps(_excerpts(cases)), "utf-8")
        return
    pool = _pool(Path(args.state_dir), Path(args.agenda_dir))
    rng = random.Random(args.seed)
    rng.shuffle(pool)
    quota = {"no-line": 22, "thin-window": 12, "short-agenda": 8}
    per_source: Counter[str] = Counter()
    per_episode: Counter[str] = Counter()
    chosen: list[dict] = []
    excerpts: dict[str, list[str]] = {}
    for case in pool:
        taken = sum(c["cause"] == case["cause"] for c in chosen)
        if taken >= quota[case["cause"]] or per_source[case["source"]] >= 6:
            continue
        if per_episode[case["uid"]] >= 2:
            continue
        if case["uid"] not in excerpts:
            excerpts.update(_excerpts([case]))
        excerpt = excerpts[case["uid"]][case["chapter_index"]]
        if not excerpt:
            continue
        case["excerpt_chars"] = len(excerpt)
        case["excerpt_sha"] = hashlib.sha256(excerpt.encode()).hexdigest()[:16]
        chosen.append(case)
        per_source[case["source"]] += 1
        per_episode[case["uid"]] += 1
        if len(chosen) >= sum(quota.values()):
            break
    SET_PATH.write_text(
        json.dumps(
            {
                "seed": args.seed,
                "pool": len(pool),
                "pool_by_cause": dict(Counter(c["cause"] for c in pool)),
                "cases": chosen,
            },
            indent=1,
            ensure_ascii=False,
        )
        + "\n",
        "utf-8",
    )
    Path(args.excerpts).write_text(
        json.dumps({c["uid"]: excerpts[c["uid"]] for c in chosen}), "utf-8"
    )
    print(f"froze {len(chosen)} cases from a pool of {len(pool)}")


def _judge(call, uid, first, rows, ids, excerpts, model) -> dict:
    """Production validation of one answered call: per chapter, the titles or the reasons."""
    from citypods.chapter_title_window import parse_window_answers

    try:
        answers = parse_window_answers(call.get("content") or "")
    except Exception as exc:  # noqa: BLE001 -- the model's reply is invalid
        return {i: {"fail": [f"invalid: {exc}"[:80]]} for i in ids}
    rejected: dict[str, dict] = {}
    accepted, failed = tx.finalize_transcript_titles(
        answers,
        chapters=first["chapters"],
        excerpts=excerpts[uid],
        rows=rows,
        model=model,
        route_id=call.get("route_id"),
        recipe="eval",
        rejected=rejected,
    )
    out = {c: {"short": e["short"], "standard": e["standard"]} for c, e in accepted.items()}
    out.update({c: {"fail": r, "answer": rejected.get(c)} for c, r in failed.items()})
    return out


def run(args: argparse.Namespace) -> None:
    from dataclasses import replace

    import eval_chapter_titles as harness

    from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
    from citypods.provider_chapter_titles import CHAPTERS_PER_JOB, OUTPUT_TOKENS_PER_CHAPTER

    data = json.loads(SET_PATH.read_text("utf-8"))
    excerpts = json.loads(Path(args.excerpts).read_text("utf-8"))
    cases = data["cases"]
    done: set[str] = set()
    results: dict[str, Any] = {"stages": []}
    # Answered calls are checkpointed (one JSON line each), so a rate-limited route is retried
    # without repeating them, and a route failure never hands a chapter to the next model.
    checkpoint = Path(args.excerpts).with_suffix(f".{args.tag}.jsonl")
    seen: dict[tuple, dict] = {}
    if checkpoint.exists():
        for line in checkpoint.read_text("utf-8").splitlines():
            row = json.loads(line)
            seen[(row["model"], tuple(row["call"]["ids"]))] = row["call"]
    for spec in args.stage:
        model, _, route = spec.partition("@")
        params = {"reasoning_effort": "low"} if route.startswith("orcarouter") else None
        harness.override_route(model, route or None, params)
        backend = LiteLLMBackend(
            replace(LLMBackendConfig.from_env(), model=model, mode="direct", timeout_seconds=300.0)
        )
        by_uid: dict[str, list[dict]] = {}
        for case in cases:
            if case["id"] not in done:
                by_uid.setdefault(case["uid"], []).append(case)
        jobs = []
        for uid, group in by_uid.items():
            lengths = {c["id"]: len(excerpts[uid][c["chapter_index"]]) for c in group}
            for ids in tx.pack_transcript_jobs(
                [c["id"] for c in group], lengths, max_chapters=CHAPTERS_PER_JOB
            ):
                jobs.append((uid, ids, [c for c in group if c["id"] in ids]))

        def attempt(
            uid: str, ids: list[str], unit: list[dict], backend=backend, model=model
        ) -> dict:
            first = unit[0]
            rows = [(c["id"], c["chapter_index"]) for c in unit]
            messages = tx.build_transcript_messages(
                body=first["body"],
                published=first["published"],
                chapters=first["chapters"],
                excerpts=excerpts[uid],
                rows=rows,
            )
            budget = OUTPUT_TOKENS_PER_CHAPTER * (len(rows) + 1)
            call = harness._call(backend, messages, budget, harness.WINDOW_CONTRACT, route_max=True)
            call["ids"] = ids
            call["prompt_chars"] = sum(len(m["content"]) for m in messages)
            if call.get("answered"):
                call["cases"] = _judge(call, uid, first, rows, ids, excerpts, model)
            return call

        calls: dict[tuple, dict] = {
            tuple(ids): seen[(model, tuple(ids))]
            for _uid, ids, _unit in jobs
            if (model, tuple(ids)) in seen
        }
        for passes in range(args.passes):
            todo = [j for j in jobs if tuple(j[1]) not in calls]
            if not todo:
                break
            if passes:
                print(f"[{model}] {len(todo)} calls left; waiting {args.wait}s", file=sys.stderr)
                time.sleep(args.wait)
            for uid, ids, unit in todo:
                call = attempt(uid, ids, unit)
                if not call.get("answered"):
                    print(f"[{model}] route failure; pausing this pass", file=sys.stderr)
                    break  # the route is limited: wait rather than burn the rest of the pass
                calls[tuple(ids)] = call
                with checkpoint.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"model": model, "call": call}) + "\n")
                print(f"[{model}] {len(calls)}/{len(jobs)} calls", file=sys.stderr, flush=True)
        if len(calls) < len(jobs):
            raise SystemExit(f"{model}: {len(jobs) - len(calls)} calls still unanswered")
        for call in calls.values():
            done.update(cid for cid, o in call["cases"].items() if "short" in o)
        results["stages"].append(
            {"model": model, "route": route or None, "calls": list(calls.values())}
        )
    out = EVAL_DIR / "results" / f"transcript-{args.tag}.json"
    out.write_text(json.dumps(results, indent=1, ensure_ascii=False) + "\n", "utf-8")
    print(f"wrote {out}")


def report(args: argparse.Namespace) -> None:
    data = json.loads(SET_PATH.read_text("utf-8"))
    cases = {c["id"]: c for c in data["cases"]}
    run_data = json.loads(Path(args.result).read_text("utf-8"))
    accepted: dict[str, dict] = {}
    for stage in run_data["stages"]:
        calls = stage["calls"]
        reasons: Counter[str] = Counter()
        n = 0
        for call in calls:
            for cid, out in call["cases"].items():
                n += 1
                if "short" in out:
                    accepted[cid] = {**out, "model": stage["model"]}
                else:
                    reasons.update(out["fail"])
        tokens = sum(
            (c.get("prompt_tokens") or 0) + (c.get("completion_tokens") or 0) for c in calls
        )
        ok = sum(1 for c in calls for o in c["cases"].values() if "short" in o)
        print(
            f"{stage['model']}: {len(calls)} calls, {n} chapters asked, {ok} accepted, "
            f"{tokens} tokens, failures {dict(reasons)}"
        )
    print(f"\nchain: {len(accepted)}/{len(cases)} accepted")
    by_cause = Counter(cases[c]["cause"] for c in accepted)
    total = Counter(c["cause"] for c in cases.values())
    print("by cause:", {k: f"{by_cause[k]}/{total[k]}" for k in total})
    if args.titles:
        for cid, case in cases.items():
            provider = case["chapters"][case["chapter_index"]]["title"]
            got = accepted.get(cid)
            title = got["short"] if got else "(not accepted)"
            print(f"  {case['cause']:12} {case['chapter_index']:2} {provider[:30]!r:34} -> {title}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    fr = sub.add_parser("freeze")
    fr.add_argument("--state-dir")
    fr.add_argument("--agenda-dir")
    fr.add_argument("--excerpts", required=True)
    fr.add_argument("--seed", type=int, default=3036)
    fr.add_argument("--refill", action="store_true")
    ru = sub.add_parser("run")
    ru.add_argument("--excerpts", required=True)
    ru.add_argument("--stage", action="append", required=True, help="MODEL or MODEL@ROUTE_ID")
    ru.add_argument("--tag", required=True)
    ru.add_argument("--passes", type=int, default=40, help="retry passes over unanswered calls")
    ru.add_argument("--wait", type=int, default=600, help="seconds between passes")
    rp = sub.add_parser("report")
    rp.add_argument("result")
    rp.add_argument("--titles", action="store_true")
    args = parser.parse_args()
    {"freeze": freeze, "run": run, "report": report}[args.cmd](args)


if __name__ == "__main__":
    main()
