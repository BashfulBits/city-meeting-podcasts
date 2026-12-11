"""Ask every anchor and sibling judge the same frozen questions, for scoring against human labels.

    citypods-env python scripts/judge_eval_cohort.py freeze --state-dir <pulled state> --since DATE
    citypods-env python scripts/judge_eval_cohort.py run      # submit, or collect what finished

``freeze`` samples first-tier tag and moment questions the production anchors answered since
``--since`` (a second run appends new ones). ``run`` sends each judge every question it can take,
ignoring the family-independence rules that route production work, and is safe to repeat. Nothing
is written to the judging ledger: answers live in ``--dir`` (``results.json``), so calibration,
display and adjudication never see them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DEFAULT_DIR = Path.home() / ".cache" / "citypods" / "judge-eval"
ANCHORS = (
    "gemini/gemini-decision-1",
    "perplexity/pplx-decider-v1.3",
    "karpo-9b-fp8",
    "karpo-12b-fp8",
)
SIBLINGS = ("openrouter/nvidia/nemotron-3.5-super-vl:free", "qwen/qwen3.8-27b")
# Yes/no questions only; "usefulness" (a grade) and "best" (a choice) are not labelled this way.
QUESTIONS = {"tag": ("supported",), "moment": ("supported", "publishable")}
PER_EPISODE = 6
# Bucket copies of the two files, so a CI run can continue where the last one stopped.
REMOTE = {name: f"judge-eval/{name}" for name in ("cohort.json", "results.json")}


def _rank(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def timed(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """LLM tag evidence carries ``start`` and its chapter per item; the judge evidence builder
    reads ``t`` and a top-level ``chapter_id``, so production never judges those tags. Adapt a
    copy for this evaluation only."""
    items = [e for e in payload.get("evidence") or [] if isinstance(e, Mapping)]
    if not items or "t" in items[0] or items[0].get("start") is None:
        return payload
    return {
        **payload,
        "chapter_id": payload.get("chapter_id") or items[0].get("chapter_id"),
        "evidence": [{**items[0], "t": items[0]["start"]}, *items[1:]],
    }


def select(candidates: Sequence[Mapping[str, Any]], limit: int) -> list[Mapping[str, Any]]:
    """Deterministic round-robin over (city, producer) strata, at most PER_EPISODE per episode."""
    strata: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for row in sorted(candidates, key=lambda r: _rank(r["key"])):
        strata[(row["source"], str(row["producer_model"]))].append(row)
    queues = [strata[key] for key in sorted(strata, key=lambda k: _rank("|".join(k)))]
    chosen: list[Mapping[str, Any]] = []
    per_episode: Counter = Counter()
    while queues and len(chosen) < limit:
        for queue in queues:
            while queue:
                row = queue.pop(0)
                if per_episode[row["episode_uid"]] < PER_EPISODE:
                    per_episode[row["episode_uid"]] += 1
                    chosen.append(row)
                    break
            if len(chosen) >= limit:
                break
        queues = [queue for queue in queues if queue]
    return chosen


def sync(directory: Path, *, upload: bool) -> None:
    from citypods.config import load_site_config
    from citypods.storage import make_storage

    site = load_site_config("config/site_config.yml")
    storage = make_storage(site, site.get("base_url", ""), directory / "out")
    directory.mkdir(parents=True, exist_ok=True)
    for name, key in REMOTE.items():
        path = directory / name
        if not upload:
            if storage.exists(key):
                storage.get_file(key, path)
        elif path.exists():
            storage.put_file(key, path, "application/json")


def freeze(args) -> int:
    from citypods.config import load_site_config
    from citypods.http import make_session
    from citypods.judging import ledger
    from citypods.judging.tasks import task
    from citypods.judging.texts import build_episode_texts, tag_definitions
    from citypods.records import load_records, record_to_episode
    from citypods.stages import _read_judge_transcript_bytes
    from citypods.storage import make_storage

    site = load_site_config("config/site_config.yml")
    storage = make_storage(site, site.get("base_url", ""), args.dir / "out")
    cohort_path = args.dir / "cohort.json"
    cohort = json.loads(cohort_path.read_text()) if cohort_path.exists() else []
    known = {row["key"] for row in cohort}
    episodes: dict[str, Any] = {}
    candidates: dict[str, list[dict]] = defaultdict(list)
    for path in sorted((args.state_dir / "sources").glob("*/episodes.json")):
        source = path.parent.name
        for record in load_records(args.state_dir, source).values():
            if not record.get("judging"):
                continue
            episode = record_to_episode(record)
            if not episode.transcript_key:
                continue
            # Episodes the anchors worked on in the window: where LLM tags (never judged, see
            # ``timed``) are sampled from.
            active = any(
                r.get("judge_role") == "anchor" and str(r.get("judged_at")) >= args.since
                for entry in (record["judging"].get("subjects") or {}).values()
                for r in entry.get("judgments") or []
            )
            for name, questions in QUESTIONS.items():
                for subject in task(name).subjects(episode):
                    for question in questions:
                        key = f"{subject.subject_id}|{question}"
                        recent = any(
                            r.get("judge_role") == "anchor"
                            and r.get("question_id") == question
                            and str(r.get("judged_at")) >= args.since
                            for r in ledger.judgments(subject)
                        )
                        from_llm = name == "tag" and subject.producer_model is not None
                        if key in known or not (recent or (from_llm and active)):
                            continue
                        episodes[subject.episode_uid] = (episode, subject.episode_uid)
                        candidates["llm_tag" if from_llm else name].append(
                            {
                                "key": key,
                                "source": source,
                                "task": name,
                                "question_id": question,
                                "subject_id": subject.subject_id,
                                "episode_uid": subject.episode_uid,
                                "group": subject.group,
                                "producer_model": subject.producer_model,
                                "payload": timed(subject.payload),
                            }
                        )
    definitions = tag_definitions()
    texts: dict[str, Any] = {}
    added: list[dict] = []
    session, metrics = make_session(), Counter()
    for pool, name, limit in (
        ("tag", "tag", args.tags),
        ("llm_tag", "tag", args.llm_tags),
        ("moment", "moment", args.moments),
    ):
        spec = task(name)
        # Over-select: some transcripts cannot rebuild first-tier evidence.
        picked, kept = select(candidates[pool], limit * 2), 0
        for row in picked:
            if kept >= limit:
                break
            uid = row["episode_uid"]
            if uid not in texts:
                episode = episodes[uid][0]
                raw = _read_judge_transcript_bytes(
                    storage, episode.transcript_key, session, metrics
                )
                texts[uid] = build_episode_texts(episode, raw, definitions)
            question = spec.question(row["question_id"])
            subject = _subject(row)
            evidence = spec.evidence(subject, spec.first_tier, texts[uid])
            if evidence is None or row["key"] in known:
                continue
            known.add(row["key"])
            kept += 1
            added.append(
                {
                    **row,
                    "tier": spec.first_tier,
                    "evidence": evidence.text,
                    "evidence_digest": evidence.digest,
                    "instruction": question.instruction,
                    "prompt_version": question.prompt_version,
                    "batch": datetime.now(UTC).isoformat(timespec="seconds"),
                }
            )
    args.dir.mkdir(parents=True, exist_ok=True)
    cohort_path.write_text(json.dumps(cohort + added, indent=1, default=str))
    print(f"added {len(added)} questions, cohort now {len(cohort) + len(added)}")
    print(Counter((r["task"], r["source"]) for r in added).most_common())
    return 0


def _subject(row: Mapping[str, Any]):
    from citypods.judging.tasks import Subject

    return Subject(
        task=row["task"],
        subject_id=row["subject_id"],
        episode_uid=row["episode_uid"],
        group=row["group"],
        producer_model=row["producer_model"],
        payload=row["payload"],
    )


def packets(cohort: Sequence[Mapping[str, Any]]):
    """(model, backend, packet) per judge, deterministic for a given cohort batch."""
    from dataclasses import replace

    from citypods.judging.backends import Item, anchor_backend_class
    from citypods.judging.packing import pack
    from citypods.judging.runner import _sibling_backend
    from citypods.judging.tasks import Evidence, task

    for batch in sorted({row["batch"] for row in cohort}):
        items = [
            Item(
                task(row["task"]).question(row["question_id"]),
                row["tier"],
                Evidence(row["tier"], row["evidence"], row["evidence_digest"]),
                (_subject(row),),
                "routine",
            )
            for row in cohort
            if row["batch"] == batch
        ]
        for model in (*ANCHORS, *SIBLINGS):
            role = "anchor" if model in ANCHORS else "sibling"
            backend = (
                anchor_backend_class(model)(None) if role == "anchor" else _sibling_backend(model)
            )
            usable = [
                [item]
                for item in items
                if not model.startswith("karpo-") or item.subjects[0].task == "tag"
            ]
            result = pack(usable, backend, purpose=f"judge:{role}", role=role, judge_model=model)
            for packet in result.packets:
                # Karpo rejects a repeated question. Drop repeats inside the packet only, so
                # packets without any keep the recipe they were first submitted under.
                unique = tuple({item.qid: item for item in packet.items}.values())
                if model.startswith("karpo-") and len(unique) < len(packet.items):
                    packet = replace(packet, items=unique)
                yield model, backend, packet


def run(args) -> int:
    from dataclasses import replace

    from citypods.compute.base import JobResult
    from citypods.compute.llm import LiteLLMBackend, LLMBackendConfig
    from citypods.compute.llm_work import LLMWorkTracker
    from citypods.config import load_site_config
    from citypods.storage import make_storage

    cohort = json.loads((args.dir / "cohort.json").read_text())
    results_path = args.dir / "results.json"
    results = (
        json.loads(results_path.read_text())
        if results_path.exists()
        else {"answers": {}, "done_packets": []}
    )
    site = load_site_config("config/site_config.yml")
    storage = make_storage(site, site.get("base_url", ""), args.dir / "out")
    backend = LiteLLMBackend(
        replace(
            LLMBackendConfig.from_env(),
            model=ANCHORS[0],
            additional_models=(),
            mode="dispatch",
        ),
        storage=storage,
    )
    tracker = LLMWorkTracker()
    counts: Counter = Counter()
    for model, judge, packet in packets(cohort):
        if packet.recipe_hash in results["done_packets"]:
            counts[(model, "done")] += len(packet.items)
            continue
        if args.dry_run:
            counts[(model, "would_send")] += len(packet.items)
            continue
        try:
            work = tracker.item(
                packet.purpose, packet.items[0].subjects[0].episode_uid, producer="judge"
            )
            outcome = work.backend(backend).run_inference(judge.build(packet))
        except Exception as exc:  # noqa: BLE001 -- report and carry on with the other packets
            counts[(model, f"error:{type(exc).__name__}")] += len(packet.items)
            print(f"{model}: {exc}"[:300])
            continue
        if isinstance(outcome, JobResult):
            answered = results["answers"].setdefault(model, {})
            for subject, row in judge.parse(packet, outcome.output):
                answered[f"{subject.subject_id}|{row['question_id']}"] = row
            results["done_packets"].append(packet.recipe_hash)
            counts[(model, "collected")] += len(packet.items)
        else:
            counts[(model, "pending")] += len(packet.items)
        results_path.write_text(json.dumps(results, indent=1, default=str))
        print(f"{model}: {type(outcome).__name__}", flush=True)
    for (model, state), n in sorted(counts.items()):
        print(f"{model:48} {state:12} {n}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    parser.add_argument(
        "--sync", action="store_true", help="restore from and save to the bucket (CI)"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    frz = sub.add_parser("freeze")
    frz.add_argument("--state-dir", type=Path, required=True)
    frz.add_argument("--since", default=(datetime.now(UTC) - timedelta(days=7)).date().isoformat())
    frz.add_argument("--tags", type=int, default=160, help="rule-matched tags")
    frz.add_argument("--llm-tags", type=int, default=120)
    frz.add_argument("--moments", type=int, default=80)
    send = sub.add_parser("run")
    send.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.sync:
        sync(args.dir, upload=False)
    try:
        return freeze(args) if args.command == "freeze" else run(args)
    finally:
        if args.sync:
            sync(args.dir, upload=True)


if __name__ == "__main__":
    raise SystemExit(main())
