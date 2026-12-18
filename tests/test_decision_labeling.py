"""The decision labeling sheet and its conversion to judge probes (review/71)."""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

from citypods.judging.probes import parse_probes
from citypods.judging.tasks import task

ROOT = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sheet = _load("build_decision_labeling_sheet")
gold = _load("decision_labels_to_gold")
scorer = _load("serve_decision_scorer")


def _episode(uid):
    return {
        "episode_uid": uid,
        "title": f"Council {uid}",
        "chapters": [
            {"chapter_id": "0", "title": "Item 1", "start": 0.0, "end": 600.0},
            {"chapter_id": "1", "title": "Item 2", "start": 600.0, "end": None},
        ],
        "segments": [
            {"start": i * 10.0, "end": (i + 1) * 10.0, "text": f"line {i} of the meeting"}
            for i in range(120)
        ],
    }


def _decision(kind, start, chapter="0", **extra):
    return {
        "chapter_id": chapter,
        "decision_type": kind,
        "quote": f"vote {kind} at {start}",
        "start": float(start),
        "end": float(start) + 8,
        "confidence": 0.9,
        "explanation": f"The council {kind} the item.",
        "provider_model": "zai/glm-5.3-flash",
        **extra,
    }


def _moments(tmp_path, per_meeting):
    path = tmp_path / "episodes.jsonl"
    rows = []
    for uid, decisions in per_meeting.items():
        rows.append(
            {
                "row": {"episode_uid": uid, "split_output": {"decisions": decisions}},
                "split": None,
                "fresh": None,
            }
        )
    path.write_text("\n".join(json.dumps(r) for r in rows))
    return path


def test_sample_spreads_over_meetings_and_decision_types(tmp_path):
    per = {
        "a": [_decision("approved", 100 + i * 20) for i in range(6)],
        "b": [_decision("denied", 100 + i * 20, "1") for i in range(6)],
        "c": [_decision("deferred", 100), _decision("tabled", 140)],
    }
    chosen = sheet.pick(per, 6, seed=1)
    assert len(chosen) == 6
    assert {row["decision_type"] for _uid, row in chosen} == {
        "approved",
        "denied",
        "deferred",
        "tabled",
    }
    assert {uid for uid, _row in chosen} == {"a", "b", "c"}
    assert sheet.pick(per, 6, seed=1) == chosen  # deterministic


def test_the_sheet_shows_the_exact_evidence_a_judge_would_read(tmp_path):
    episodes = {"a": _episode("a")}
    rows, evidence = sheet.build(episodes, {"a": [_decision("approved", 300)]}, 5, seed=1)
    [row] = rows
    assert row["id"].startswith("decision-") and row["recorded_type"] == "approved"
    assert row["time"] == "5:00" and row["agenda_item"] == "Item 1"
    assert row["evidence"] == evidence[row["id"]]["evidence"]
    assert "Recorded outcome: approved" in row["evidence"] and "line 30" in row["evidence"]
    assert row["outcome_correct"] == row["final_vote"] == ""


def test_filled_labels_become_valid_probes_and_an_error_rate(tmp_path):
    episodes = {"a": _episode("a")}
    decisions = [_decision("approved", 100 + i * 60) for i in range(4)]
    rows, evidence = sheet.build(episodes, {"a": decisions}, 4, seed=1)
    answers = [("yes", "yes"), ("no", "yes"), ("yes", "no"), ("unsure", "")]
    for row, (outcome, final) in zip(rows, answers, strict=True):
        row["outcome_correct"], row["final_vote"] = outcome, final
    built = gold.build_gold(rows, evidence, "test", "2026-12-17")
    # 3 outcome answers (yes, no, yes) + 3 final answers (yes, yes, no); unsure and blank skipped.
    assert len(built) == 6
    probes = parse_probes(task("decision"), built)
    assert {p.question_id for p in probes} == {"supported", "final"}
    assert all(p.id.startswith("decision-") and p.tier == "T1" for p in probes)
    summary = gold.summarize(rows)
    assert summary["outcome_correct"] == {"yes": 2, "no": 1, "no_rate": 0.333}
    assert summary["final_vote"]["no"] == 1
    assert summary["wrong_by_recorded_type"] == {"approved": 1}


def test_converter_is_idempotent_and_rejects_nothing_silently(tmp_path):
    episodes = {"a": _episode("a")}
    rows, evidence = sheet.build(episodes, {"a": [_decision("denied", 200)]}, 1, seed=1)
    rows[0]["outcome_correct"] = "no"
    csv_path = tmp_path / "decision-labeling-sheet.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=sheet.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    csv_path.with_suffix(".evidence.json").write_text(json.dumps(evidence))
    out = tmp_path / "decision" / "gold.json"
    assert gold.main(["--sheet", str(csv_path), "--gold", str(out)]) == 0
    first = json.loads(out.read_text())
    assert len(first) == 1 and first[0]["verdict"] is False
    assert gold.main(["--sheet", str(csv_path), "--gold", str(out)]) == 0
    assert json.loads(out.read_text()) == first


def test_the_committed_sheet_and_its_evidence_sidecar_agree():
    base = Path(__file__).resolve().parents[1] / "evals" / "judge" / "decision" / "labeling"
    csv_path = base / "decision-labeling-sheet.csv"
    if not csv_path.exists():
        pytest.skip("no committed sheet")
    with csv_path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    evidence = json.loads((base / "decision-labeling-sheet.evidence.json").read_text())
    assert rows and {r["id"] for r in rows} == set(evidence)
    assert all(r["evidence"] == evidence[r["id"]]["evidence"] for r in rows)


def test_decision_scorer_updates_sheet_and_builds_gold(tmp_path):
    episodes = {"a": _episode("a")}
    rows, evidence = sheet.build(episodes, {"a": [_decision("approved", 200)]}, 1, seed=1)
    csv_path = tmp_path / "decision-labeling-sheet.csv"
    ev_path = tmp_path / "decision-labeling-sheet.evidence.json"
    gold_path = tmp_path / "decision" / "gold.json"
    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=sheet.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    ev_path.write_text(json.dumps(evidence))

    rid = rows[0]["id"]
    assert "approved" in scorer.render_page(rows)
    res = scorer.update_row(csv_path, {"id": rid, "outcome_correct": "yes", "final_vote": "no"})
    assert res["done"] == 1 and res["total"] == 1

    summary = scorer.build_gold_from_sheet(csv_path, ev_path, gold_path)
    assert summary["total"] == 2
    assert summary["outcome_correct"] == {"yes": 1, "no": 0, "no_rate": 0.0}
    assert summary["final_vote"] == {"yes": 0, "no": 1, "no_rate": 1.0}
    probes = parse_probes(task("decision"), json.loads(gold_path.read_text()))
    assert {p.question_id for p in probes} == {"supported", "final"}
