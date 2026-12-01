"""Measure reference-title candidates on the chapter-agenda main set only.

Run with --sheet to write an independent labeling sheet. Pass that sheet back via --labels
once reviewed; blank labels remain unscored. No model or network access is used.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from citypods.reference_chapters import reference_match, resolve_reference_title  # noqa: E402

MAIN = ROOT / "evals" / "chapter-agenda"


def score(labels: dict[str, dict] | None = None) -> tuple[dict, list[dict]]:
    manifest = json.loads((MAIN / "manifest.json").read_text())
    gold = json.loads((MAIN / "gold.json").read_text())
    chapters = {episode["uid"]: episode["chapters"] for episode in gold["episodes"]}
    feeds = defaultdict(
        lambda: {
            "references": 0,
            "resolved": 0,
            "labeled": 0,
            "correct": 0,
            "truncated": 0,
            "wrong_item": 0,
            "classified": 0,
        }
    )
    sheet = []
    for episode in manifest["episodes"]:
        feed = episode["slug"]
        stats = feeds[feed]
        for index, chapter in enumerate(chapters[episode["uid"]]):
            title = chapter.get("title", "")
            if not reference_match(title):
                continue
            stats["references"] += 1
            candidate = resolve_reference_title(title, episode["agenda_text"])
            if candidate is None:
                continue
            stats["resolved"] += 1
            key = f"{episode['uid']}:{index}"
            row = (labels or {}).get(key)
            if row is not None:
                if row.get("candidate") != candidate or row.get("provider_title") != title:
                    raise ValueError(f"label does not match current candidate: {key}")
                label = row.get("correct")
                if label is not None and not isinstance(label, bool):
                    raise ValueError(f"label must be true, false, or null: {key}")
                detail = row.get("label")
                if detail not in (None, "correct", "truncated", "wrong"):
                    raise ValueError(f"label detail must be correct/truncated/wrong: {key}")
                if detail is not None and label != (detail == "correct"):
                    raise ValueError(f"label detail contradicts correct flag: {key}")
                if label is not None:
                    stats["labeled"] += 1
                    stats["correct"] += int(label)
                    # Optional `label` splits a failure: right item but cut short, or wrong item.
                    stats["truncated"] += int(detail == "truncated")
                    stats["wrong_item"] += int(detail == "wrong")
                    stats["classified"] += int(detail is not None)
            sheet.append(
                {
                    "id": key,
                    "feed": feed,
                    "body": episode["body"],
                    "provider_title": title,
                    "candidate": candidate,
                    "correct": None,
                }
            )
    if labels and set(labels) - {row["id"] for row in sheet}:
        raise ValueError("labeling sheet contains candidates absent from the current run")
    report = {}
    for feed, stats in sorted(feeds.items()):
        if not stats["references"]:
            continue
        stats["resolution_rate"] = stats["resolved"] / stats["references"]
        stats["precision"] = stats["correct"] / stats["labeled"] if stats["labeled"] else None
        # Right agenda item, whether or not the title was complete. Only rows carrying the optional
        # `label` detail can say where a failure is, so the denominator is those rows, not all rows.
        stats["location_precision"] = (
            (stats["correct"] + stats["truncated"]) / stats["classified"]
            if stats["classified"]
            else None
        )
        stats["precision_status"] = (
            "labeled candidates only" if stats["labeled"] else "candidates pending human labels"
        )
        report[feed] = stats
    total_references = sum(row["references"] for row in report.values())
    total_resolved = sum(row["resolved"] for row in report.values())
    report["_total"] = {
        "references": total_references,
        "resolved": total_resolved,
        "resolution_rate": total_resolved / total_references if total_references else None,
        "precision_status": "See per-feed independently labeled counts",
    }
    return report, sheet


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sheet", type=Path)
    parser.add_argument("--labels", type=Path)
    args = parser.parse_args()
    labels = None
    if args.labels:
        rows = json.loads(args.labels.read_text())
        labels = {row["id"]: row for row in rows}
        if len(labels) != len(rows):
            raise ValueError("duplicate candidate IDs in labeling sheet")
    report, sheet = score(labels)
    if args.sheet:
        args.sheet.write_text(json.dumps(sheet, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
