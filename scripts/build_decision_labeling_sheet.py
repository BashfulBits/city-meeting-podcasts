"""Build the decision and vote labeling sheet (review/71).

A human reads each AI-recorded decision beside the transcript around its vote and says whether the
recorded outcome is right and whether the vote finally decides the item. Their answers become the
``decision`` task's probes (``scripts/decision_labels_to_gold.py`` -> ``evals/judge/decision/``)
and, before any judge exists, the measured error rate that says whether a judge is worth running.

The sheet shows exactly the evidence a judge would read (``citypods.judging.decision_task``), so a
human label and a judge verdict answer the same question about the same text.

Inputs (both produced by the moments-split eval tooling, GH#3223):

* ``--episodes``: JSON list of ``{episode_uid, title, chapters, segments}``;
* ``--moments``: an eval run's ``episodes.jsonl``; each row's split output (``split.split``) or
  unsplit output (``row.unsplit_output``) supplies ``decisions``.

Run:  python scripts/build_decision_labeling_sheet.py --episodes E.json --moments R/episodes.jsonl \
          --out-dir evals/judge/decision/labeling --n 50
"""

from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from citypods.judging.decision_task import DECISION_TASK  # noqa: E402
from citypods.judging.subjects import decision_subject_id  # noqa: E402
from citypods.judging.tasks import EpisodeTexts, Subject  # noqa: E402

COLUMNS = [
    "id",
    "meeting",
    "time",
    "agenda_item",
    "recorded_type",
    "recorded_explanation",
    "vote_quote",
    "evidence",
    # Human columns. outcome_correct and final_vote take yes / no / unsure.
    "outcome_correct",
    "final_vote",
    "correct_type",
    "notes",
]


def mmss(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 60}:{s % 60:02d}"


def load_decisions(moments: Path) -> dict[str, list[dict[str, Any]]]:
    """Episode uid -> decisions from an eval run's rows (split output first)."""
    found: dict[str, list[dict[str, Any]]] = {}
    for line in moments.read_text(encoding="utf-8").splitlines():
        data = json.loads(line)
        row = data["row"]
        uid = row["episode_uid"]
        split = (data.get("split") or {}).get("split") or {}
        output = row.get("split_output") or row.get("unsplit_output") or {}
        decisions = split.get("decisions") or output.get("decisions") or []
        if decisions:
            found[uid] = [d for d in decisions if isinstance(d, dict)]
    return found


def pick(
    by_meeting: dict[str, list[dict[str, Any]]], n: int, seed: int
) -> list[tuple[str, dict[str, Any]]]:
    """A deterministic sample that spreads over meetings and over decision types."""
    rng = random.Random(seed)
    pools = {uid: rng.sample(rows, len(rows)) for uid, rows in sorted(by_meeting.items())}
    chosen: list[tuple[str, dict[str, Any]]] = []
    per_meeting: Counter[str] = Counter()
    per_type: Counter[str] = Counter()
    while len(chosen) < n and any(pools.values()):
        candidates = [(uid, row) for uid, rows in pools.items() for row in rows if rows]
        # Rarest recorded type first, then the meeting with the fewest picks, then stable order.
        uid, row = min(
            candidates,
            key=lambda item: (
                per_type[str(item[1].get("decision_type"))],
                per_meeting[item[0]],
                item[0],
                str(item[1].get("quote")),
            ),
        )
        pools[uid].remove(row)
        chosen.append((uid, row))
        per_meeting[uid] += 1
        per_type[str(row.get("decision_type"))] += 1
    return chosen


def build(episodes: dict[str, dict[str, Any]], decisions, n: int, seed: int):
    rows, evidence = [], {}
    for uid, decision in pick(decisions, n, seed):
        ep = episodes[uid]
        texts = EpisodeTexts(
            segments=ep["segments"],
            chapters=tuple(
                (str(c["chapter_id"]), str(c.get("title") or ""), c["start"], c.get("end"))
                for c in ep["chapters"]
            ),
        )
        subject = Subject(
            task="decision",
            subject_id=decision_subject_id(uid, decision),
            episode_uid=uid,
            group=uid,
            producer_model=decision.get("provider_model"),
            payload=decision,
        )
        t1 = DECISION_TASK.evidence(subject, "T1", texts)
        if t1 is None:
            continue
        row_id = "decision-" + subject.subject_id.removeprefix("subj-")[:12]
        chapter = next(
            (c for c in ep["chapters"] if str(c["chapter_id"]) == decision.get("chapter_id")), {}
        )
        rows.append(
            {
                "id": row_id,
                "meeting": f"{ep['title']} ({uid[:8]})",
                "time": mmss(float(decision.get("start") or 0)),
                "agenda_item": str(chapter.get("title") or "")[:140],
                "recorded_type": decision.get("decision_type"),
                "recorded_explanation": decision.get("explanation") or "",
                "vote_quote": decision.get("quote"),
                "evidence": t1.text,
                "outcome_correct": "",
                "final_vote": "",
                "correct_type": "",
                "notes": "",
            }
        )
        evidence[row_id] = {"tier": "T1", "evidence": t1.text}
    return rows, evidence


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--episodes", type=Path, required=True)
    ap.add_argument("--moments", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--seed", type=int, default=1)
    args = ap.parse_args(argv)
    episodes = {e["episode_uid"]: e for e in json.loads(args.episodes.read_text(encoding="utf-8"))}
    decisions = {uid: rows for uid, rows in load_decisions(args.moments).items() if uid in episodes}
    rows, evidence = build(episodes, decisions, args.n, args.seed)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    with (args.out_dir / "decision-labeling-sheet.csv").open(
        "w", newline="", encoding="utf-8"
    ) as fh:
        writer = csv.DictWriter(fh, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    (args.out_dir / "decision-labeling-sheet.evidence.json").write_text(
        json.dumps(evidence, indent=1, sort_keys=True)
    )
    types = Counter(r["recorded_type"] for r in rows)
    meetings = Counter(r["meeting"] for r in rows)
    print(f"{len(rows)} rows over {len(meetings)} meetings; types {dict(types)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
