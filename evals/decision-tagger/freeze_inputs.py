"""Freeze a deterministic 30-chapter input set for the decision-tagger eval (#2675 / #2705).

Reads ``evals/open-weight-decision/manifest.json``, ``gold.json``, and ``config/taxonomy.yml``
and writes ``evals/decision-tagger/frozen_inputs.json`` (inputs only, no gold labels).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
OWD_DIR = REPO_ROOT / "evals" / "open-weight-decision"
TAXONOMY_PATH = REPO_ROOT / "config" / "taxonomy.yml"
OUT_PATH = Path(__file__).resolve().parent / "frozen_inputs.json"


def select_chapters(
    manifest: dict[str, Any], gold: dict[str, Any], target: int = 30
) -> list[dict[str, Any]]:
    """Select ``target`` chapters stratified across dev/holdout, preferring non-empty gold."""
    gold_ch = gold.get("chapters", {})
    by_split: dict[str, list[dict[str, Any]]] = {"dev": [], "holdout": []}
    for ch in manifest["chapters"]:
        split = ch.get("split", "dev")
        has_gold = bool(gold_ch.get(ch["chapter_id"], {}).get("tags"))
        by_split.setdefault(split, []).append((not has_gold, ch["chapter_id"], ch))

    selected: list[dict[str, Any]] = []
    half = target // 2
    for split in ("dev", "holdout"):
        items = sorted(by_split.get(split, []), key=lambda row: (row[0], row[1]))
        for _, _, ch in items[:half]:
            selected.append(
                {
                    "chapter_id": ch["chapter_id"],
                    "split": ch["split"],
                    "src": ch["src"],
                    "uid": ch["uid"],
                    "title": ch["title"],
                    "episode_title": ch["episode_title"],
                    "text": ch["text"],
                    "truncated": ch.get("truncated", False),
                    "shown_tags": [t["id"] for t in ch.get("tags", [])],
                }
            )
    selected.sort(key=lambda ch: (ch["split"], ch["chapter_id"]))
    return selected[:target]


def main() -> int:
    manifest = json.loads((OWD_DIR / "manifest.json").read_text())
    gold = json.loads((OWD_DIR / "gold.json").read_text())
    tax = yaml.safe_load(TAXONOMY_PATH.read_text())
    taxonomy = [
        {
            "id": t["id"],
            "label": t["label"],
            "description": t["description"],
            "group": t["group"],
        }
        for t in tax["tags"]
    ]
    chapters = select_chapters(manifest, gold, target=30)
    payload = {
        "version": 1,
        "source_set": "evals/open-weight-decision",
        "taxonomy_version": tax.get("version"),
        "taxonomy": taxonomy,
        "chapters": chapters,
    }
    OUT_PATH.write_text(json.dumps(payload, indent=2) + "\n")
    print(f"Wrote {len(chapters)} chapters and {len(taxonomy)} taxonomy tags to {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
