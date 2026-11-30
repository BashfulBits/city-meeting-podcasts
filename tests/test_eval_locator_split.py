"""Offline tests for the split evaluation harness (synthetic data; no provider call)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from citypods.chapter_locator import LocatorAgendaItem, LocatorUnit
from citypods.chapter_locator_split import plan_fixed_windows

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import eval_locator_split as ev  # noqa: E402


def units(n=300):
    return [LocatorUnit(f"u{i + 1:05d}", i * 30.0, i * 30.0 + 28, "word " * 30) for i in range(n)]


AGENDA = [LocatorAgendaItem(i, f"Item {i}", f"Evidence {i}") for i in range(4)]


def resp(*pairs):
    return json.dumps(
        {
            "anchors": [
                {
                    "agenda_item_index": i,
                    "unit_id": u.id,
                    "transition_quote": "quote text",
                    "confidence": 0.8,
                    "rationale": "r",
                }
                for i, u in pairs
            ]
        }
    )


def test_fixed_windows_part_counts_and_overlap():
    us = units()
    for arm, (parts, overlap) in ev.ARMS.items():
        ws = ev.arm_windows(us, arm)
        assert len(ws) == parts
        if parts > 1:
            assert ws[0].overlap_s == overlap and ws[1].first < ws[0].last
    assert len(plan_fixed_windows(us, 3)) == 3
    with pytest.raises(ValueError):
        plan_fixed_windows(us[:1], 3)


def test_arm_requests_have_full_agenda_and_no_note_for_unsplit():
    us = units()
    u_req = ev.arm_requests(AGENDA, us, "U")
    assert len(u_req) == 1
    s3 = ev.arm_requests(AGENDA, us, "S3")
    assert len(s3) == 3
    for w, msgs in s3:
        assert f"part {w.part} of 3" in msgs[0]["content"]
        assert json.loads(msgs[1]["content"])["agenda_items"][3]["index"] == 3


def test_merge_arm_responses_valid_and_invalid_parts():
    us = units()
    ws = ev.arm_windows(us, "S2")
    p1 = resp((0, us[10]))
    p2 = resp((1, us[250]))
    ok = ev.merge_arm_responses(4, us, ws, [p1, p2])
    assert ok.valid and ok.anchors == {0: us[10].start, 1: us[250].start}
    assert ok.cuts == (ws[0].cut_after,)
    out_of_window = resp((0, us[290]))  # not in part 1's units
    assert not ev.merge_arm_responses(4, us, ws, [out_of_window, p2]).valid
    assert not ev.merge_arm_responses(4, us, ws, [p1, None]).valid
    with pytest.raises(ValueError):
        ev.merge_arm_responses(4, us, ws, [p1])


def meeting(valid=True, anchors=None, parts=(), cuts=()):
    return {"valid": valid, "anchors": anchors or {}, "parts": list(parts), "cuts": list(cuts)}


def frozen(split_hits=True):
    gold = {f"m{i}": {"0": 100.0, "1": 1000.0, "2": 2000.0} for i in range(6)}
    base = {m: meeting(anchors={"0": 100.0, "1": 1010.0, "2": 2500.0}) for m in gold}
    good = {"0": 105.0, "1": 1010.0, "2": 2010.0 if split_hits else 2500.0}
    parts = [
        {"part": 1, "start": 0, "end": 1500, "anchors": {"0": 105.0, "1": 1010.0}},
        {"part": 2, "start": 1400, "end": 3000, "anchors": {"2": good["2"]}},
    ]
    split = {m: meeting(anchors=good, parts=parts, cuts=[1450.0]) for m in gold}
    return {"gold": gold, "arms": {"U": base, "S2": split}}


def test_score_known_numbers():
    result = ev.score(frozen())
    u, s2 = result["arms"]["U"]["stats"], result["arms"]["S2"]["stats"]
    assert u["recall"] == pytest.approx(200 / 3 * 1.0, abs=0.01)  # 2 of 3 per meeting
    assert s2["recall"] == 100.0
    assert s2["valid_meetings"] == 6 and s2["false_anchors"] == 0
    assert result["arms"]["S2"]["vs_U"]["diff"] == pytest.approx(100 / 3, abs=0.01)
    assert result["arms"]["S2"]["pass_bar"]["2_non_inferior"] is True


def test_invalid_meetings_are_misses_and_fail_validity():
    data = frozen()
    data["arms"]["S2"]["m0"] = meeting(valid=False)
    result = ev.score(data)
    s2 = result["arms"]["S2"]
    assert s2["stats"]["valid_meetings"] == 5 and s2["stats"]["hits"] == 15
    assert s2["pass_bar"]["1_validity_all"] is False


def test_false_anchor_detected_and_bar_fails():
    data = frozen()
    for m in data["gold"]:
        data["arms"]["U"][m]["anchors"]["2"] = 2000.0  # baseline has no wrong anchors
        # part 1 (0-1500) anchors item 2 whose gold start (2000) is outside it
        data["arms"]["S2"][m]["parts"][0]["anchors"]["2"] = 900.0
    s2 = ev.score(data)["arms"]["S2"]
    assert s2["stats"]["false_anchors"] == 6
    assert s2["stats"]["false_anchor_rate"] == pytest.approx(100 * 6 / 24)
    assert s2["pass_bar"]["4_false_anchor"] is False


def test_seam_recall_counts_targets_near_the_cut():
    data = frozen()
    data["gold"] = {m: {"0": 100.0, "1": 1400.0} for m in data["gold"]}
    for m in data["gold"]:
        data["arms"]["S2"][m]["anchors"] = {"0": 100.0}  # misses the seam item
    stats = ev.score(data)["arms"]["S2"]["stats"]
    assert stats["seam_cases"] == 6 and stats["seam_recall"] == 0.0
    assert stats["non_seam_recall"] == 100.0


def test_baseline_required_and_report_and_cli(tmp_path, capsys):
    with pytest.raises(ValueError, match="arm U"):
        ev.score({"gold": {}, "arms": {}})
    path = tmp_path / "frozen.json"
    path.write_text(json.dumps(frozen()))
    assert ev.main(["--results", str(path), "--write", str(tmp_path / "out.json")]) == 0
    out = capsys.readouterr().out
    assert "S2: valid 6/6" in out and "not computed here" in out
