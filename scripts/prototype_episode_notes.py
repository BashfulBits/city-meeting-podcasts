"""Prototype: sectioned episode notes built from stored moments data (not shipped).

Takes one unsplit-eval run (``--run-dir``) whose episodes carry ``summary_points``,
``pull_quotes`` and ``decisions`` and writes Markdown notes per meeting:

* chapter length drives structure: a chapter that takes at least ``--major-share`` of the
  meeting (and ``--major-min`` minutes) gets its own section, with a bullet count and a pull-quote
  allowance that grow with its minutes; the rest are grouped into short "Also covered" bullets;
* code assembles the Decisions list and the pull quotes from the stored candidates (nothing the
  model writes can add a quote or a decision);
* one model call writes only the lede, the section headings/summary/bullets and the grouped
  bullets, from per-chapter points (never the transcript).

Inputs (both built outside this repo's tracked files by the moments-split eval tooling, GH#3223):

* ``--episodes``: JSON list of ``{episode_uid, title, chapters, segments}``;
* ``--moments``: JSONL, one row per episode, ``{"row": {"episode_uid", "unsplit_output":
  {"summary_points", "pull_quotes", "decisions"}}}``.

Prototype only (GH#3272): it does not touch records, feeds or the site, and runs one direct model
call per meeting. See review/70.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pydantic import BaseModel, ConfigDict, Field  # noqa: E402

from citypods.compute.base import InferenceJob  # noqa: E402
from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig  # noqa: E402
from citypods.compute.structured import (  # noqa: E402
    parse_structured_json,
    register_response_model,
    response_model,
)

CONTRACT = "episode-notes-prototype"

SYSTEM = (
    "You write scannable episode notes for a civic meeting from per-chapter summary points. "
    "Use only what the points state: do not invent votes, names, numbers, dates or outcomes, and "
    "do not editorialize. Write short, plain fragments, not paragraphs. Return one JSON object "
    "with: lede (1-2 sentences naming the body and the main outcomes); sections (one per "
    "MAJOR chapter, in the given order: chapter_id, heading of at most 8 words, summary of one "
    "sentence, bullets of short key points, as many as the section's target); also_covered "
    "(group MINOR chapters of similar kind into bullets of at most 25 words each; one bullet may "
    "cover several chapters and lists their chapter_ids; every minor chapter appears in exactly "
    "one bullet)."
)


def _models():
    class Section(BaseModel):
        model_config = ConfigDict(extra="forbid")
        chapter_id: str = Field(min_length=1, max_length=160)
        heading: str = Field(min_length=1, max_length=90)
        summary: str = Field(min_length=1, max_length=320)
        bullets: list[str] = Field(default_factory=list, max_length=8)

    class Bullet(BaseModel):
        model_config = ConfigDict(extra="forbid")
        text: str = Field(min_length=1, max_length=220)
        chapter_ids: list[str] = Field(default_factory=list, max_length=12)

    class Notes(BaseModel):
        model_config = ConfigDict(extra="forbid")
        lede: str = Field(min_length=1, max_length=500)
        sections: list[Section] = Field(default_factory=list, max_length=12)
        also_covered: list[Bullet] = Field(default_factory=list, max_length=12)

    return Notes


def mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}:{s % 60:02d}"


def chapter_spans(chapters: list[dict[str, Any]], total_s: float) -> dict[str, dict[str, Any]]:
    spans: dict[str, dict[str, Any]] = {}
    for i, ch in enumerate(chapters):
        start = float(ch.get("start") or 0.0)
        end = ch.get("end")
        if end is None:
            end = chapters[i + 1]["start"] if i + 1 < len(chapters) else total_s
        spans[str(ch["chapter_id"])] = {
            "title": re.sub(r"\s+", " ", str(ch.get("title") or ""))[:110],
            "start": start,
            "end": float(end),
            "minutes": max(0.0, (float(end) - start) / 60.0),
        }
    return spans


def plan(spans: dict[str, dict[str, Any]], total_min: float, share: float, floor_min: float):
    major, minor = [], []
    for cid, s in spans.items():
        (major if s["minutes"] >= max(floor_min, share * total_min) else minor).append(cid)
    plan_rows = {}
    for cid in major:
        m = spans[cid]["minutes"]
        plan_rows[cid] = {
            "bullets": max(1, min(6, round(m / 8))),
            "quotes": 0 if m < 10 else min(3, 1 + int(m // 25)),
        }
    return major, minor, plan_rows


def build_messages(title, spans, major, minor, plan_rows, points, decisions):
    def pt(cid):
        return next((p["text"] for p in points if str(p["chapter_id"]) == cid), "")

    def decs(cid):
        return [
            f"{d['decision_type']}: {d.get('explanation') or ''}"[:260]
            for d in decisions
            if str(d["chapter_id"]) == cid
        ]

    payload = {
        "meeting": title,
        "major_chapters": [
            {
                "chapter_id": cid,
                "title": spans[cid]["title"],
                "minutes": round(spans[cid]["minutes"]),
                "target_bullets": plan_rows[cid]["bullets"],
                "point": pt(cid),
                "decisions": decs(cid),
            }
            for cid in major
        ],
        "minor_chapters": [
            {
                "chapter_id": cid,
                "title": spans[cid]["title"],
                "minutes": round(spans[cid]["minutes"], 1),
                "point": pt(cid),
                "decisions": decs(cid),
            }
            for cid in minor
        ],
    }
    return [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def pick_quotes(quotes, cid, n):
    rows = [q for q in quotes if str(q.get("chapter_id")) == cid]
    rows.sort(key=lambda q: -(float(q.get("confidence") or 0) + float(q.get("quality_score") or 0)))
    chosen = sorted(rows[:n], key=lambda q: float(q.get("start") or 0))
    return chosen


def render(title, notes, spans, major, plan_rows, quotes, decisions) -> str:
    out = [f"**{title}**", "", notes["lede"], ""]
    by_id = {s["chapter_id"]: s for s in notes["sections"]}
    for cid in major:
        s = by_id.get(cid)
        if not s:
            continue
        out += [
            f"### {s['heading']} · {round(spans[cid]['minutes'])} min · "
            f"[{mmss(spans[cid]['start'])}]",
            s["summary"],
        ]
        out += [f"- {b}" for b in s["bullets"]]
        for q in pick_quotes(quotes, cid, plan_rows[cid]["quotes"]):
            text = str(q["quote"]).strip()
            text = text[:300].rsplit(" ", 1)[0] + "…" if len(text) > 300 else text
            out += ["", f"> “{text}” [{mmss(float(q['start']))}]"]
        out.append("")
    if notes["also_covered"]:
        out += ["### Also covered"]
        out += [f"- {b['text']}" for b in notes["also_covered"]]
        out.append("")
    if decisions:
        out += ["### Decisions"]
        for d in sorted(decisions, key=lambda d: float(d.get("start") or 0)):
            label = str(d["decision_type"]).replace("_", " ")
            expl = (d.get("explanation") or "").strip()
            out.append(f"- **{label}** [{mmss(float(d['start']))}] {expl}")
    return "\n".join(out)


def apply_reasoning(model: str, level: str) -> None:
    """In-process only: send the route's own ``reasoning_controls[level]`` on every call.

    ``LiteLLMBackend.run_inference`` refuses an explicit ``reasoning_level`` (it is for
    ``run_immediate`` with a deadline and the dispatch ledger), so the prototype sets the route's
    request params directly, the same body the Worker sends for that level.
    """
    from citypods.compute import llm_policy

    for rid, route in list(llm_policy.ROUTE_REGISTRY.items()):
        params = llm_policy.route_reasoning_controls(route, level)
        if params and llm_policy.canonical_model(route.model) == llm_policy.canonical_model(model):
            llm_policy.ROUTE_REGISTRY[rid] = replace(route, request_params_json=json.dumps(params))
    for key, routes in list(llm_policy.ROUTE_CANDIDATES.items()):
        llm_policy.ROUTE_CANDIDATES[key] = tuple(
            llm_policy.ROUTE_REGISTRY.get(r.route_id, r) for r in routes
        )


class Caller:
    """One direct model call at a time, spaced, with a call log."""

    def __init__(self, model: str, log_path: Path, min_interval: float, reasoning: str | None):
        import time

        self._time = time
        self.model = model
        self.min_interval = min_interval
        self.reasoning = reasoning
        self.last_end = 0.0
        self.log = log_path.open("a", encoding="utf-8")
        if reasoning:
            apply_reasoning(model, reasoning)
        self.backend = LiteLLMBackend(
            replace(LLMBackendConfig.from_env(), model=model, mode="direct")
        )

    def __call__(self, messages: list[dict[str, Any]], max_tokens: int, tag: str) -> dict[str, Any]:
        wait = self.last_end + self.min_interval - self._time.monotonic()
        if self.last_end and wait > 0:
            self._time.sleep(wait)
        started = self._time.time()
        row: dict[str, Any] = {"tag": tag, "model": self.model}
        inputs: dict[str, Any] = {
            "messages": messages,
            "structured_output": CONTRACT,
            "max_tokens": max_tokens,
        }
        try:
            result = self.backend.run_inference(
                InferenceJob(task="moment-extraction", inputs=inputs, recipe_hash=f"proto-{tag}")
            )
            row["ok"] = True
            return result.output
        except Exception as exc:  # noqa: BLE001 - logged, surfaced to the caller
            row["ok"] = False
            row["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
            raise
        finally:
            self.last_end = self._time.monotonic()
            row["seconds"] = round(self._time.time() - started, 1)
            self.log.write(json.dumps(row) + "\n")
            self.log.flush()


def parse_notes(output: dict[str, Any]) -> dict[str, Any]:
    choices = output.get("choices") if isinstance(output, dict) else None
    content = choices[0]["message"]["content"] if choices else None
    if not isinstance(content, str):
        raise ValueError("model reply had no JSON content")
    return response_model(CONTRACT).model_validate(parse_structured_json(content)).model_dump()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--episodes", type=Path, required=True)
    ap.add_argument("--moments", type=Path, required=True)
    ap.add_argument("--uids", required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--model", default="zai/glm-5.3-flash")
    ap.add_argument("--reasoning", default=None, help="reasoning_level for the call, e.g. low")
    ap.add_argument("--major-share", type=float, default=0.12)
    ap.add_argument("--major-min", type=float, default=6.0)
    ap.add_argument("--min-interval", type=float, default=12.0)
    args = ap.parse_args()

    register_response_model(CONTRACT, _models())
    golden = {e["episode_uid"]: e for e in json.loads(args.episodes.read_text())}
    data = {}
    for line in args.moments.read_text().splitlines():
        row = json.loads(line)["row"]
        if row.get("unsplit_output"):
            data[row["episode_uid"]] = row["unsplit_output"]
    args.out.mkdir(parents=True, exist_ok=True)
    call = Caller(args.model, args.out / "calls.jsonl", args.min_interval, args.reasoning)
    for uid in args.uids.split(","):
        ep, u = golden[uid], data[uid]
        total_s = float(ep["segments"][-1]["end"])
        spans = chapter_spans(ep["chapters"], total_s)
        major, minor, plan_rows = plan(spans, total_s / 60, args.major_share, args.major_min)
        messages = build_messages(
            ep["title"], spans, major, minor, plan_rows, u["summary_points"], u["decisions"]
        )
        notes = None
        for attempt in range(3):
            try:
                notes = parse_notes(call(messages, 32768, f"{uid}-{attempt}"))
                break
            except Exception as exc:  # noqa: BLE001 - recorded, retried
                print(uid, "attempt", attempt, type(exc).__name__, str(exc)[:80], flush=True)
        if notes is None:
            print(uid, "FAILED", flush=True)
            continue
        seen = [s["chapter_id"] for s in notes["sections"]] + [
            c for b in notes["also_covered"] for c in b["chapter_ids"]
        ]
        missing = sorted(set(spans) - set(seen))
        md = render(ep["title"], notes, spans, major, plan_rows, u["pull_quotes"], u["decisions"])
        (args.out / f"{uid}.md").write_text(md, encoding="utf-8")
        (args.out / f"{uid}.json").write_text(
            json.dumps(
                {
                    "plan": {c: plan_rows[c] for c in major},
                    "minor": minor,
                    "missing_chapters": missing,
                    "notes": notes,
                },
                indent=1,
            )
        )
        print(
            uid,
            "ok",
            f"major={len(major)} minor={len(minor)} words={len(md.split())} missing={missing}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
