"""Ask every anchor, sibling and adjudicator judge the same frozen questions, to score them.

    citypods-env python scripts/judge_eval_cohort.py freeze --state-dir <pulled state> --since DATE
    citypods-env python scripts/judge_eval_cohort.py run      # submit, or collect what finished

``freeze`` samples first-tier tag and moment questions the production anchors answered since
``--since`` (a second run appends new ones). ``run`` sends each judge every question it can take,
ignoring the family-independence rules that route production work, and is safe to repeat. Nothing
is written to the judging ledger: answers live in ``--dir`` (``results.json``), so calibration,
display and adjudication never see them.

``freeze`` also keeps ``variants.json``: each LLM tag question again, on the passage production sent
before it read the quote's ``start`` (centred on the chapter's start). It measures how often that
window changed the answer. The copies are not part of the cohort, so they are never labelled; their
answers are ``results.json``'s ``chapter_start_answers``, scored against the same labels.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping, Sequence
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
ADJUDICATORS = ("zai/glm-5.3-flash", "deepseek/deepseek-v4.1-flash")
# Adjudicators answer only batches frozen since the second labelled set: set 1 was scored for them
# directly, and their daily quota is shared with live adjudication.
ADJUDICATORS_SINCE = "2026-12-22T21:14:49+00:00"
# Yes/no questions only; "usefulness" (a grade) and "best" (a choice) are not labelled this way.
QUESTIONS = {"tag": ("supported",), "moment": ("supported", "publishable")}
PER_EPISODE = 6
# Bucket copies of the two files, so a CI run can continue where the last one stopped.
REMOTE = {name: f"judge-eval/{name}" for name in ("cohort.json", "results.json", "variants.json")}
OLD_WINDOW = "chapter_start"


def _rank(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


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


def without_quote_times(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """``payload`` as production read it before ``start``: no time on LLM evidence. Early cohort
    rows carry a ``t`` this script copied from ``start``, so that is dropped too."""
    return {
        **payload,
        "evidence": [
            {k: v for k, v in item.items() if k != "t"}
            if isinstance(item, Mapping) and "start" in item
            else item
            for item in payload.get("evidence") or []
        ],
    }


def window_variant(row: Mapping[str, Any], texts: Any) -> dict[str, Any] | None:
    """``row``'s question on the old chapter-start window.

    None when it cannot be built, or when ``texts`` no longer rebuilds the cohort's own passage (a
    changed tag definition, chapter or transcript would then be measured along with the window)."""
    from citypods.judging.tag_task import _evidence
    from citypods.tags import _contains_text

    old_row = {**row, "payload": without_quote_times(row["payload"])}
    current = _evidence(_subject(row), row["tier"], texts)
    evidence = _evidence(_subject(old_row), row["tier"], texts, quoted_start=False)
    if evidence is None or current is None or current.text != row["evidence"]:
        return None

    def quoted(text: str) -> bool:
        # The header names the tag and chapter, which can themselves match a quote.
        body = text.split("Transcript:\n", 1)[-1]
        return any(_contains_text(body, q) for q in quotes)

    quotes = [
        str(item["quote"])
        for item in row["payload"].get("evidence") or []
        if isinstance(item, Mapping) and item.get("where") == "transcript" and item.get("quote")
    ]
    return {
        **old_row,
        "variant": OLD_WINDOW,
        "evidence": evidence.text,
        "evidence_digest": evidence.digest,
        # Identical text is not asked again: the answer is the cohort's own.
        "same_text": evidence.text == row["evidence"],
        "quote_in_window": quoted(evidence.text),
        "quote_in_cohort_window": quoted(row["evidence"]),
    }


def llm_tag_rows(cohort: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [row for row in cohort if row["task"] == "tag" and row["producer_model"]]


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
    judged: dict[str, Any] = {}
    candidates: dict[str, list[dict]] = defaultdict(list)
    for path in sorted((args.state_dir / "sources").glob("*/episodes.json")):
        source = path.parent.name
        for record in load_records(args.state_dir, source).values():
            if not record.get("judging"):
                continue
            episode = record_to_episode(record)
            if not episode.transcript_key:
                continue
            judged[str(episode.uid or episode.guid)] = episode
            # Episodes the anchors worked on in the window: where LLM tags are sampled from.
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
                                "payload": subject.payload,
                            }
                        )
    definitions = tag_definitions()
    texts: dict[str, Any] = {}
    added: list[dict] = []
    session, metrics = make_session(), Counter()

    def episode_texts(uid: str, episode: Any):
        if uid not in texts:
            raw = _read_judge_transcript_bytes(storage, episode.transcript_key, session, metrics)
            texts[uid] = build_episode_texts(episode, raw, definitions)
        return texts[uid]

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
            question = spec.question(row["question_id"])
            subject = _subject(row)
            evidence = spec.evidence(subject, spec.first_tier, episode_texts(uid, episodes[uid][0]))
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
    variants_path = args.dir / "variants.json"
    variants = json.loads(variants_path.read_text()) if variants_path.exists() else []
    have = {row["key"] for row in variants}
    batch = datetime.now(UTC).isoformat(timespec="seconds")
    skipped = 0
    for row in llm_tag_rows(cohort + added):
        if row["key"] in have:
            continue
        episode = judged.get(row["episode_uid"])
        variant = episode and window_variant(row, episode_texts(row["episode_uid"], episode))
        if not variant:
            skipped += 1
            continue
        variants.append({**variant, "batch": batch})
        have.add(row["key"])
    variants_path.write_text(json.dumps(variants, indent=1, default=str))
    asked = [row for row in variants if not row["same_text"]]
    print(
        f"old-window copies: {len(variants)} ({len(asked)} differ, {skipped} could not be built); "
        f"quote inside the old window {sum(r['quote_in_window'] for r in variants)}, "
        f"inside the cohort window {sum(r['quote_in_cohort_window'] for r in variants)}"
    )
    print(f"added {len(added)} questions, cohort now {len(cohort) + len(added)}")
    if repeated := duplicate_keys(cohort + added):
        print(f"warning: {len(repeated)} cohort questions are repeated")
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


def duplicate_keys(rows: Sequence[Mapping[str, Any]]) -> list[str]:
    """Keys that appear on more than one row: the same question frozen twice."""
    counts = Counter(row["key"] for row in rows)
    return sorted(key for key, n in counts.items() if n > 1)


def _answer_key(item) -> str:
    return f"{item.subjects[0].subject_id}|{item.question_id}"


def unanswered(packet, answered: Mapping[str, Any]) -> tuple:
    """The packet's items that have no stored answer for this judge, each question once.

    A packet answered before #3242 dropped repeated cohort rows can still hold one twice; asking
    for it twice is rejected by every judge's response model (repeated answer id), so a re-ask
    never repeats a question."""
    kept = {_answer_key(i): i for i in packet.items if _answer_key(i) not in answered}
    return tuple(kept.values())


COMPANIONS = 2


def with_companions(packet, companions: Sequence[Any]):
    """``packet`` plus up to ``COMPANIONS`` other questions, as a new request.

    A one-item packet is its own re-ask, so a judge that garbled its single answer (a mangled
    answer id) would be sent the same request again. Companions change the request; only the
    packet's own questions are stored from the reply (``run``'s ``only``)."""
    from dataclasses import replace

    own = {item.qid for item in packet.items}
    extra = [item for item in companions if item.qid not in own][:COMPANIONS]
    return replace(packet, items=(*packet.items, *extra)) if extra else None


def judge_role(model: str) -> str:
    if model in ANCHORS:
        return "anchor"
    return "adjudicator" if model in ADJUDICATORS else "sibling"


def regroup(leftover: Mapping[tuple[str, str], tuple[Any, list]]):
    """New packets of the items left unanswered, per (destination, judge), as queue entries."""
    from citypods.judging.packing import pack

    for (destination, model), (judge, items) in sorted(leftover.items()):
        role = judge_role(model)
        # A question can be left over twice (the cohort repeats a few); ask each once.
        unique = list({(i.subjects[0].subject_id, i.qid): i for i in items}.values())
        result = pack(
            [[i] for i in unique], judge, purpose=f"judge:{role}", role=role, judge_model=model
        )
        for packet in result.packets:
            yield destination, (model, judge, packet), True


def packets(cohort: Sequence[Mapping[str, Any]], done: Collection[str] = ()):
    """(model, backend, packet) per judge, deterministic for a given cohort batch.

    A packet never repeats a question: every judge's response model rejects a repeated answer id
    (Karpo rejects the repeated question outright), and the repeat never carries new information.
    Cohorts frozen before #2995 hold a few repeated rows, so repeats are dropped here, inside the
    packet only. A packet already answered under its original recipe (``done``) keeps that recipe
    so it is not sent again; packets without a repeat are untouched.
    """
    from dataclasses import replace

    from citypods.judging.backends import Item, anchor_backend_class
    from citypods.judging.packing import pack
    from citypods.judging.runner import _adjudicator_backend, _sibling_backend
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
        later = ADJUDICATORS if batch >= ADJUDICATORS_SINCE else ()
        for model in (*ANCHORS, *SIBLINGS, *later):
            role = judge_role(model)
            if role == "anchor":
                backend = anchor_backend_class(model)(None)
            elif role == "adjudicator":
                backend = _adjudicator_backend()
            else:
                backend = _sibling_backend(model)
            # Karpo packs tags and moments apart: its tag packets keep the recipes they were
            # answered under, instead of being repacked beside the moment questions. Every other
            # judge keeps its single packing.
            if model.startswith("karpo-"):
                groups = [
                    [[item] for item in items if item.subjects[0].task == task_name]
                    for task_name in ("tag", "moment")
                ]
            else:
                groups = [[[item] for item in items]]
            results = [
                pack(group, backend, purpose=f"judge:{role}", role=role, judge_model=model)
                for group in groups
                if group
            ]
            for packet in (p for result in results for p in result.packets):
                unique = tuple({item.qid: item for item in packet.items}.values())
                if len(unique) < len(packet.items) and packet.recipe_hash not in done:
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
    variants_path = args.dir / "variants.json"
    variants = json.loads(variants_path.read_text()) if variants_path.exists() else []
    results_path = args.dir / "results.json"
    results = (
        json.loads(results_path.read_text())
        if results_path.exists()
        else {"answers": {}, "done_packets": []}
    )
    repeated = duplicate_keys(cohort)
    if repeated:
        print(f"warning: {len(repeated)} cohort questions are repeated; packets send each once")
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
    # Packed apart, so each packet's answers have one destination.
    finished = set(results["done_packets"])
    sends = [("answers", p) for p in packets(cohort, finished)] + [
        (f"{OLD_WINDOW}_answers", p)
        for p in packets([row for row in variants if not row["same_text"]], finished)
    ]
    # Items a finished packet left unanswered whose own re-ask would repeat a request already made
    # (a one-item packet is its own re-ask). They are packed together at the end, so the request
    # is a new one; as the set shrinks the request changes again, so it cannot loop.
    leftover: dict[tuple[str, str], tuple[Any, list]] = {}
    # Other questions of the same judge, to change the request of a stuck one-item packet.
    companions: dict[tuple[str, str], list] = {}
    for destination, (model, _judge, packet) in sends:
        companions.setdefault((destination, model), []).extend(packet.items[:COMPANIONS])
    queue = [(destination, send, False) for destination, send in sends]
    regrouped_all = False
    index = 0
    while True:
        if index == len(queue):
            if regrouped_all or not leftover:
                break
            regrouped_all = True
            queue.extend(regroup(leftover))
            continue
        destination, (model, judge, packet), regrouped = queue[index]
        index += 1
        only: set[str] | None = None  # the questions whose answers are stored from this reply
        have = results.get(destination, {}).get(model, {})
        missing = unanswered(packet, have)
        if not missing:
            counts[(model, "done")] += len(packet.items)
            continue
        if packet.recipe_hash in results["done_packets"] or len(missing) < len(packet.items):
            # A judge can reply without answering every question; parse() drops those, yet the
            # packet is finished. Ask again for just the unanswered ones, as a new packet. A
            # packet whose recipe changed (a new packing rule) is cut the same way, so questions
            # already answered are never asked, or overwritten, again.
            if not regrouped:
                counts[(model, "done")] += len(packet.items) - len(missing)
            packet = replace(packet, items=missing)
            if packet.recipe_hash in results["done_packets"]:
                if regrouped:
                    # Asked as this very set already, and still unanswered: ask it once more
                    # beside other questions, which is a different request.
                    padded = with_companions(packet, companions.get((destination, model), ()))
                    if padded is None or padded.recipe_hash in results["done_packets"]:
                        counts[(model, "unanswered")] += len(missing)
                        continue
                    only = {_answer_key(item) for item in missing}
                    packet = padded
                else:
                    leftover.setdefault((destination, model), (judge, []))[1].extend(missing)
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
            answered = results.setdefault(destination, {}).setdefault(model, {})
            for subject, row in judge.parse(packet, outcome.output):
                key = f"{subject.subject_id}|{row['question_id']}"
                if only is None or key in only:
                    answered[key] = row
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
