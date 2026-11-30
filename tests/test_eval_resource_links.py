"""review/64 PR 2: eval scorer + labeling sheet (offline)."""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location(
    "eval_resource_links", ROOT / "scripts" / "eval_resource_links.py"
)
E = importlib.util.module_from_spec(spec)
spec.loader.exec_module(E)

UNIT = {"uid": "u1", "text": "Item 4\nunder Tax Code Section 11.18 the exemption\nend"}


def test_pending_without_gold():
    out = E.score([UNIT], None)
    assert out["status"] == "pending human labels"
    assert out["rendered_links"] == 1 and "link_precision" not in out


def test_partial_labels_stay_pending():
    gold = {"labels": [{"uid": "other", "quote": "x", "verdict": "correct", "target_url": None}]}
    assert E.score([UNIT], gold)["status"] == "pending human labels"


def test_scored_correct_wrong_and_recall():
    gold = {
        "labels": [
            {
                "uid": "u1",
                "quote": "Tax Code Section 11.18",
                "verdict": "correct",
                "target_url": None,
            }
        ]
    }
    out = E.score([UNIT], gold)
    assert out["status"] == "scored" and out["link_precision"] == 1.0 and out["passes_bar"]
    gold["labels"][0]["verdict"] = "wrong"
    out = E.score([UNIT], gold)
    assert out["wrong_rendered"] == 1 and not out["passes_bar"]
    gold["labels"][0].update(verdict="correct", target_url="https://elsewhere.example/x")
    assert E.score([UNIT], gold)["wrong_rendered"] == 1


def test_private_verdict_fails_bar():
    gold = {
        "labels": [
            {
                "uid": "u1",
                "quote": "Tax Code Section 11.18",
                "verdict": "private",
                "target_url": None,
            }
        ]
    }
    out = E.score([UNIT], gold)
    assert out["privacy_leaks"] == 1 and not out["passes_bar"]


def test_committed_manifests_disjoint_and_sheet_consistent():
    main = json.loads((ROOT / "evals/resource-links/manifest.json").read_text())["units"]
    hold = json.loads((ROOT / "evals/resource-links/holdout/manifest.json").read_text())["units"]
    assert not {u["uid"] for u in main} & {u["uid"] for u in hold}
    rows = list(csv.DictReader((ROOT / "evals/resource-links/labeling-sheet.csv").open()))
    assert rows and all(r["human_verdict"] == "" for r in rows)  # human gold is never pre-filled
    assert list(rows[0]) == E.SHEET_FIELDS
    assert not (ROOT / "evals/resource-links/gold.json").exists()
