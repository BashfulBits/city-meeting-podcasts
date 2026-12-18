"""Turn a filled decision labeling sheet into judge probes and an error-rate summary (review/71).

Reads ``decision-labeling-sheet.csv`` (filled in by a human) and its ``.evidence.json`` sidecar,
and writes ``evals/judge/decision/gold.json``: one binary probe per answered question,

* ``outcome_correct``  yes/no  ->  question ``supported``;
* ``final_vote``       yes/no  ->  question ``final``.

``unsure`` and blank cells are skipped. Existing gold entries are kept (re-running with the same
sheet changes nothing). Every entry is validated by the judging probe parser before anything is
written. The summary it prints is the measured error rate of the recorded decisions, which is what
decides whether a decision judge is worth its cost.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from citypods.judging.probes import parse_probes  # noqa: E402
from citypods.judging.tasks import task  # noqa: E402

QUESTIONS = {"outcome_correct": "supported", "final_vote": "final"}
VERDICTS = {"yes": True, "y": True, "no": False, "n": False}


def build_gold(
    rows: list[dict[str, str]], evidence: dict[str, dict[str, str]], source: str, added: str
) -> list[dict[str, Any]]:
    gold: list[dict[str, Any]] = []
    for row in rows:
        entry = evidence.get(row["id"])
        if entry is None:
            continue
        for column, question in QUESTIONS.items():
            verdict = VERDICTS.get((row.get(column) or "").strip().lower())
            if verdict is None:
                continue
            gold.append(
                {
                    "id": f"{row['id']}-{question}",
                    "question_id": question,
                    "tier": entry["tier"],
                    "evidence": entry["evidence"],
                    "verdict": verdict,
                    "source": source,
                    "added": added,
                }
            )
    return gold


def summarize(rows: list[dict[str, str]]) -> dict[str, Any]:
    """Share of labelled decisions whose outcome is wrong, and of votes that are procedural."""
    out: dict[str, Any] = {}
    for column in QUESTIONS:
        answers = [VERDICTS.get((r.get(column) or "").strip().lower()) for r in rows]
        yes, no = answers.count(True), answers.count(False)
        out[column] = {
            "yes": yes,
            "no": no,
            "no_rate": round(no / (yes + no), 3) if yes + no else None,
        }
    wrong = Counter(
        r["recorded_type"]
        for r in rows
        if VERDICTS.get((r.get("outcome_correct") or "").strip().lower()) is False
    )
    out["wrong_by_recorded_type"] = dict(wrong)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--sheet", type=Path, required=True)
    ap.add_argument("--evidence", type=Path, default=None)
    ap.add_argument("--gold", type=Path, default=Path("evals/judge/decision/gold.json"))
    ap.add_argument("--source", default="decision-labeling-sheet")
    args = ap.parse_args(argv)
    evidence_path = args.evidence or args.sheet.with_suffix(".evidence.json")
    with args.sheet.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    evidence = json.loads(evidence_path.read_text())
    existing = json.loads(args.gold.read_text()) if args.gold.exists() else []
    known = {entry["id"] for entry in existing}
    fresh = [
        g
        for g in build_gold(rows, evidence, args.source, date.today().isoformat())
        if g["id"] not in known
    ]
    merged = [*existing, *fresh]
    parse_probes(task("decision"), merged)  # raises on any malformed entry
    args.gold.parent.mkdir(parents=True, exist_ok=True)
    args.gold.write_text(json.dumps(merged, indent=1) + "\n", encoding="utf-8")
    print(json.dumps({"added": len(fresh), "total": len(merged), **summarize(rows)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
