"""Tier 0 resource-link evaluation (review/64 §10, GH#2250). Offline: no network, no LLM.

    python scripts/eval_resource_links.py --freeze            # (re)build manifests + labeling sheet
    python scripts/eval_resource_links.py --split main        # score (or "pending human labels")
    python scripts/eval_resource_links.py --split holdout
    python scripts/eval_resource_links.py --gold-from-sheet evals/resource-links/labeling-sheet.csv

Inputs (frozen): ``manifest.json`` = per-meeting text units. Version 1 is derived from the
committed ``evals/chapter-agenda`` agenda text (main and holdout stay meeting-disjoint, as there),
because no transcript state is available offline. Agenda text is *written*, not spoken, so v1
measures resolver behaviour on real citations; a transcript freeze is a later reviewed bump.

Ground truth is **human**: ``gold.json`` is produced only from a labeled CSV sheet
(``--gold-from-sheet``). Until a split has labels, scores are reported as ``pending human labels``
and no precision or recall is claimed.

Pass bar (review/64 §10; maintainer sets final numbers at the enabling PR):
  zero wrong or private rendered links on main and holdout; link_precision >= 0.98;
  recall >= 0.5 of gold-resolvable statute/packet mentions (deliberately low).
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from citypods.resource_links import (  # noqa: E402
    RESOLVER_TABLE_VERSION,
    RESOURCES_PIPELINE_VERSION,
    EpisodeContext,
    LedgerRow,
    quote_fails_privacy_screen,
    tier0_candidates,
)

EVAL_DIR = REPO_ROOT / "evals" / "resource-links"
AGENDA_SOURCES = {
    "main": REPO_ROOT / "evals" / "chapter-agenda" / "manifest.json",
    "holdout": REPO_ROOT / "evals" / "chapter-agenda" / "holdout" / "manifest.json",
}
SHEET_FIELDS = [
    "split", "uid", "slug", "quote", "category", "resolver", "candidate_url", "label",
    "tier0_status", "human_verdict", "human_target_url", "notes",
]  # fmt: skip
VERDICTS = {"correct", "wrong", "not_a_resource", "private"}
PRECISION_BAR = 0.98
RECALL_BAR = 0.5


def manifest_path(split: str) -> Path:
    return EVAL_DIR / ("manifest.json" if split == "main" else "holdout/manifest.json")


def gold_path(split: str) -> Path:
    return EVAL_DIR / ("gold.json" if split == "main" else "holdout/gold.json")


def unit_segments(unit: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Agenda lines as pseudo-timed segments (line index = seconds)."""
    return [
        {"start": float(i), "end": float(i) + 0.9, "text": line}
        for i, line in enumerate(str(unit.get("text") or "").splitlines())
        if line.strip()
    ]


def unit_context(unit: Mapping[str, Any]) -> EpisodeContext:
    return EpisodeContext(
        agenda_attachments=unit.get("attachments") or (),
        provider_hosts=unit.get("provider_hosts") or (),
    )


def freeze(version: int = 1) -> None:
    """Rebuild manifests and the labeling sheet from the committed agenda sets."""
    sheet: list[dict[str, str]] = []
    for split, src in AGENDA_SOURCES.items():
        episodes = json.loads(src.read_text())["episodes"]
        units = [
            {
                "uid": e["uid"], "slug": e.get("slug"), "provider": e.get("provider"),
                "body": e.get("body"), "published": e.get("published"),
                "kind": "agenda_text", "text": e.get("agenda_text") or "",
                "attachments": [], "provider_hosts": [],
            }
            for e in episodes
        ]  # fmt: skip
        out = {
            "version": version,
            "frozen_on": datetime.now(UTC).date().isoformat(),
            "source": f"evals/chapter-agenda ({split}); meeting-disjoint as there",
            "units": units,
        }
        path = manifest_path(split)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
        for unit in units:
            rows, _ = tier0_candidates(unit_segments(unit), unit_context(unit))
            for r in rows:
                sheet.append(sheet_row(split, unit, r))
    with (EVAL_DIR / "labeling-sheet.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=SHEET_FIELDS)
        w.writeheader()
        w.writerows(sheet)


def sheet_row(split: str, unit: Mapping[str, Any], r: LedgerRow) -> dict[str, str]:
    return {
        "split": split, "uid": str(unit["uid"]), "slug": str(unit.get("slug") or ""),
        "quote": r.quote, "category": r.category, "resolver": r.resolver or "",
        "candidate_url": r.candidate_url or "", "label": r.label or "",
        "tier0_status": "admitted" if r.admitted else f"rejected:{r.reject_reason}",
        "human_verdict": "", "human_target_url": "", "notes": "",
    }  # fmt: skip


def gold_from_sheet(sheet: Path) -> dict[str, Path]:
    """Turn a human-labeled sheet into gold.json per split. Unlabeled rows stay unlabeled."""
    by_split: dict[str, list[dict[str, Any]]] = {"main": [], "holdout": []}
    for row in csv.DictReader(sheet.open()):
        verdict = row["human_verdict"].strip().lower()
        if not verdict:
            continue
        if verdict not in VERDICTS:
            raise SystemExit(f"bad human_verdict {verdict!r} for {row['uid']} {row['quote']!r}")
        by_split[row["split"]].append(
            {
                "uid": row["uid"], "quote": row["quote"], "verdict": verdict,
                "target_url": row["human_target_url"].strip() or None,
            }
        )  # fmt: skip
    written = {}
    for split, labels in by_split.items():
        path = gold_path(split)
        path.write_text(json.dumps({"version": 1, "labels": labels}, indent=1) + "\n")
        written[split] = path
    return written


def _key(uid: str, quote: str) -> tuple[str, str]:
    return uid, re.sub(r"\s+", " ", quote).strip().casefold()


def score(units: Sequence[Mapping[str, Any]], gold: Mapping[str, Any] | None) -> dict[str, Any]:
    """Run Tier 0 over ``units`` and score against human gold (``None`` ⇒ pending)."""
    rendered: list[tuple[str, LedgerRow]] = []
    stats = {"units": len(units), "units_with_candidates": 0, "ungrounded_dropped": 0}
    by_resolver: dict[str, int] = {}
    leaks = 0
    for unit in units:
        rows, dropped = tier0_candidates(unit_segments(unit), unit_context(unit))
        stats["ungrounded_dropped"] += dropped
        stats["units_with_candidates"] += bool(rows)
        for r in rows:
            if r.admitted:
                rendered.append((str(unit["uid"]), r))
                by_resolver[r.resolver or "?"] = by_resolver.get(r.resolver or "?", 0) + 1
                leaks += quote_fails_privacy_screen(r.quote)
    result: dict[str, Any] = {
        "pipeline": RESOURCES_PIPELINE_VERSION,
        "resolver_table": RESOLVER_TABLE_VERSION,
        **stats,
        "rendered_links": len(rendered),
        "rendered_by_resolver": dict(sorted(by_resolver.items())),
        "privacy_leaks_screen": leaks,
    }
    labels = {_key(g["uid"], g["quote"]): g for g in (gold or {}).get("labels", [])}
    if not labels:
        result["status"] = "pending human labels"
        return result
    correct = wrong = unlabeled = 0
    for uid, r in rendered:
        g = labels.get(_key(uid, r.quote))
        if g is None:
            unlabeled += 1
        elif g["verdict"] == "correct" and g["target_url"] in (None, r.candidate_url):
            correct += 1
        else:
            wrong += 1
    if unlabeled:
        result.update(status="pending human labels", unlabeled_rendered=unlabeled)
        return result
    resolvable = [g for g in labels.values() if g["verdict"] == "correct"]
    found = {_key(u, r.quote) for u, r in rendered}
    hit = sum(1 for g in resolvable if _key(g["uid"], g["quote"]) in found)
    precision = correct / len(rendered) if rendered else None
    recall = hit / len(resolvable) if resolvable else None
    private_gold = sum(1 for g in labels.values() if g["verdict"] == "private")
    privacy_rendered = sum(
        1 for u, r in rendered if labels.get(_key(u, r.quote), {}).get("verdict") == "private"
    )
    result.update(
        status="scored",
        correct=correct, wrong_rendered=wrong, link_precision=precision, link_recall=recall,
        privacy_leaks=privacy_rendered + leaks, private_in_gold=private_gold,
        passes_bar=bool(
            wrong == 0 and privacy_rendered + leaks == 0
            and (precision is None or precision >= PRECISION_BAR)
            and (recall is None or recall >= RECALL_BAR)
        ),
    )  # fmt: skip
    return result


def run(split: str) -> dict[str, Any]:
    units = json.loads(manifest_path(split).read_text())["units"]
    gp = gold_path(split)
    gold = json.loads(gp.read_text()) if gp.exists() else None
    out = {"split": split, "date": datetime.now(UTC).date().isoformat(), **score(units, gold)}
    suffix = "" if split == "main" else "-holdout"
    path = EVAL_DIR / "results" / f"{out['date']}{suffix}.json"
    path.write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
    return out


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--split", choices=["main", "holdout"])
    p.add_argument("--freeze", action="store_true")
    p.add_argument("--set-version", type=int, default=1)
    p.add_argument("--gold-from-sheet", type=Path)
    args = p.parse_args(argv)
    if args.freeze:
        freeze(args.set_version)
    if args.gold_from_sheet:
        gold_from_sheet(args.gold_from_sheet)
    if args.split:
        print(json.dumps(run(args.split), indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
