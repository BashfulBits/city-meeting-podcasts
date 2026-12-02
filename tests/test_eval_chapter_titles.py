"""Regression tests for the GH#2859 chapter-title eval harness (review/62)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import eval_chapter_titles as ev  # noqa: E402

AGENDA = "\n".join(
    [
        "CALL TO ORDER",  # 1
        "",  # 2
        "3. CONSENT ITEMS",  # 3
        "a. Discussion and Action - Election of Officers",  # 4
        "b. Discussion and Action - Dirty MRF Resolution",  # 5
        "c. Discussion and Action - Truck Purchase",  # 6
        "4. STAFF BRIEFINGS",  # 7
        "Approval of FY 2012 Budget Adjustment to the Zero Tolerance Program",  # 8
        "Approval of FY 2012 Budget Adjustment to the Officer Recruitment Program",  # 9
        "C. PUBLIC HEARINGS",  # 10
        "1. Zoning: C814-2015-0074 - The Grove",  # 11
        "8. Final Plat: C8-2016-0116.0A - McCoy Oaks",  # 12
        "C8-2016-0109.4A - Pioneer Crossing East Section 15",  # 13
        "ADJOURN",  # 14
    ]
)


def test_compact_reference_resolves_child_of_its_own_section():
    assert ev.locate_expected("Item 3B", AGENDA) == {"status": "located", "anchor": 5}
    assert ev.locate_expected("Item 3C", AGENDA)["anchor"] == 6


def test_letter_digit_reference_prefers_section_child_over_identifier_lookalikes():
    assert ev.locate_expected("Item C8", AGENDA) == {"status": "located", "anchor": 12}


def test_lookalike_items_resolve_by_longest_shared_prefix():
    title = "B. Approval of FY 2012 Budget Adjustment to the Officer Recruitment"
    assert ev.locate_expected(title, AGENDA) == {"status": "located", "anchor": 9}


def test_blank_line_is_never_an_anchor():
    assert ev.locate_expected("Call to Order", "\n\nCALL TO ORDER\n")["anchor"] == 3


def test_addendum_reference_without_addendum_text_is_absent():
    assert ev.locate_expected("Addendum Item 3", AGENDA)["status"] == "absent"


def test_classify_position_only_and_procedural():
    assert ev.classify("Items 74 - 76 & Items 32 & 33", AGENDA)[0] == "position_only"
    assert ev.classify("B. APPROVAL OF THE MAY 2 MEETING MINUTES", AGENDA)[0] == "procedural"


def _cand(**kw):
    base = {
        "match": "item",
        "line_start": 5,
        "line_end": 5,
        "evidence_quote": "Dirty MRF Resolution",
        "short_title": "Dirty MRF Resolution",
        "standard_title": "Resolution on the Dirty Materials Recovery Facility",
    }
    return {**base, **kw}


def test_validator_accepts_exact_item_and_flags_acronym_only():
    flags = ev.validate_candidate(_cand(), {"status": "located", "anchor": 5}, AGENDA, "Item 3B")
    assert flags["hard_failures"] == []
    assert flags["item_match"] is True
    assert flags["unexplained_acronyms"] == ["MRF"]


def test_validator_rejects_adjacent_sub_item_and_overreach():
    gold = {"status": "located", "anchor": 5}
    wrong = ev.validate_candidate(
        _cand(line_start=4, line_end=4, evidence_quote="Election of Officers"),
        gold,
        AGENDA,
        "Item 3B",
    )
    assert "wrong_item" in wrong["hard_failures"]
    spill = ev.validate_candidate(
        _cand(line_start=5, line_end=6, evidence_quote="Dirty MRF Resolution"),
        gold,
        AGENDA,
        "Item 3B",
    )
    assert spill["item_match"] is False


def test_validator_flags_invented_outcome_clipping_and_unverified_quote():
    gold = {"status": "located", "anchor": 5}
    flags = ev.validate_candidate(
        _cand(standard_title="Council approved the Dirty MRF Resolution for the"),
        gold,
        AGENDA,
        "Item 3B",
    )
    assert flags["invented_outcome"] and flags["clipped"]
    flags = ev.validate_candidate(_cand(evidence_quote="Paraphrased text"), gold, AGENDA, "x")
    assert flags["evidence_unverified"]


def test_absent_gold_rewards_abstaining_only():
    gold = {"status": "absent", "expect": "item"}
    keep = {"match": "none", "short_title": "Addendum Item 3", "standard_title": "Addendum Item 3"}
    assert ev.validate_candidate(keep, gold, AGENDA, "Addendum Item 3")["item_match"] is True
    assert ev.validate_candidate(_cand(), gold, AGENDA, "Addendum Item 3")["item_match"] is False


def test_local_window_uses_only_the_provider_title():
    lines = AGENDA.splitlines()
    assert ev.local_window("Item 3B", lines, 2, 5) == (1, 14)
    start, end = ev.local_window("Unfindable chapter", lines * 20, 50, 100)
    assert end - start + 1 <= ev.WINDOW_MAX_LINES


def test_manifest_order_attribution_takes_first_document_after_each_item():
    links = [
        {"url": "https://x.granicus.com/MediaPlayer.php?a=1", "label": "A. Approval of a thing"},
        {"url": "https://x.granicus.com/MetaViewer.php?m=1", "label": "memo", "text": "x" * 400},
        {"url": "https://x.granicus.com/MetaViewer.php?m=2", "label": "later", "text": "y" * 400},
        {"url": "https://x.granicus.com/MediaPlayer.php?a=2", "label": "B. Another"},
        {"url": "https://x.granicus.com/MetaViewer.php?m=3", "label": "tiny", "text": "short"},
    ]
    pairs = ev.attribute_by_manifest_order(links)
    assert [(label, link["label"]) for label, link in pairs] == [("A. Approval of a thing", "memo")]


def test_reply_parsing_validates_contract():
    content = json.dumps(
        {"chapters": [{"id": "u:1", "match": "item", "short_title": "a", "standard_title": "b"}]}
    )
    assert ev._parse(content)["u:1"]["standard_title"] == "b"


def test_frozen_set_never_puts_pinned_or_inspected_meetings_in_test():
    rows = ev._set_chapters(include_supplement=False)
    assert all(r["split"] == "dev" for r in rows if r["uid"] in ev.PINNED)
    dev = {r["uid"] for r in rows if r["split"] == "dev"}
    test = {r["uid"] for r in rows if r["split"] == "test"}
    assert dev.isdisjoint(test)


def test_run_variant_resumes_answered_calls_and_retries_route_failures(tmp_path, monkeypatch):
    rows = [
        {"id": f"u:{i}", "uid": "u", "split": "dev", "chapter_index": i, "provider_title": "t"}
        for i in range(3)
    ]
    monkeypatch.setattr(ev, "EVAL_DIR", tmp_path)
    monkeypatch.setattr(ev, "_set_chapters", lambda: [{**r, "body": "Council"} for r in rows])
    monkeypatch.setattr(ev, "_agendas", lambda: {"u": {"agenda_text": "x"}})
    monkeypatch.setattr(ev, "_episode_chapters", lambda: {"u": []})
    monkeypatch.setattr(ev, "build_messages", lambda *a: [{"role": "user", "content": "m"}])
    monkeypatch.setattr("citypods.compute.llm.LiteLLMBackend", lambda cfg: object())
    partial = tmp_path / "results" / ".partial" / "b-m.jsonl"
    partial.parent.mkdir(parents=True)
    partial.write_text(
        json.dumps({"answered": True, "content": "old", "ids": ["u:0"]})
        + "\n"
        + json.dumps({"answered": False, "route_errors": ["429"], "ids": ["u:1"]})
        + "\n",
        "utf-8",
    )
    seen = []

    def fake_call(backend, messages, budget, contract=None):
        seen.append(len(seen))
        return {"answered": True, "content": "new"}

    monkeypatch.setattr(ev, "_call", fake_call)
    run = ev.run_variant("b", "m", "dev", 1, None)
    assert [c["ids"] for c in run["calls"]] == [["u:0"], ["u:1"], ["u:2"]]
    assert [c["content"] for c in run["calls"]] == ["old", "new", "new"]
    assert len(seen) == 2  # the answered checkpoint is never called again


def test_procedural_answer_at_a_procedural_gold_line_is_the_right_item():
    gold = {"status": "located", "expect": "item", "anchor": 14}
    cand = _cand(
        match="procedural",
        line_start=14,
        line_end=14,
        evidence_quote="ADJOURN",
        short_title="Adjournment",
        standard_title="Adjournment",
    )
    assert ev.validate_candidate(cand, gold, AGENDA, "ADJOURN Page 1 of 3")["item_match"] is True
    # The same answer at a substantive line stays wrong.
    wrong = {**cand, "line_start": 6, "line_end": 6, "evidence_quote": "Truck Purchase"}
    gold6 = {**gold, "anchor": 6}
    assert ev.validate_candidate(wrong, gold6, AGENDA, "Item 3C")["item_match"] is False


def test_score_round_counts_head_to_head_only_between_different_texts(tmp_path, monkeypatch):
    monkeypatch.setattr(ev, "EVAL_DIR", tmp_path)
    rdir = tmp_path / "rounds" / "rx"
    rdir.mkdir(parents=True)
    (rdir / "items.json").write_text(json.dumps({"items": [{"id": "u-1", "chapter": "u:1"}]}))
    key = {"u:1|k1": ["b|m", "d|m"], "u:1|k2": ["provider"]}
    (rdir / "key.json").write_text(json.dumps({"key": key}))
    scored = ev.score_round("rx", {"u-1": {"order": ["k1", "k2"]}})
    assert scored["head_to_head"]["b|m vs provider"] == "1-0"
    assert "b|m vs d|m" not in scored["head_to_head"]  # same text: a tie, not a win


def test_later_round_draws_only_fresh_chapters_pinned_included(tmp_path, monkeypatch):
    rows = [
        {"id": f"m{i}:0", "uid": f"m{i}", "split": "dev", "pinned": i == 0, "strata": []}
        for i in range(6)
    ]
    monkeypatch.setattr(ev, "EVAL_DIR", tmp_path)
    monkeypatch.setattr(ev, "_set_chapters", lambda: rows)
    first = {r["id"] for r in ev._round_chapters(3, "r1")}
    (tmp_path / "rounds" / "r1").mkdir(parents=True)
    items = [{"chapter": c} for c in first]
    (tmp_path / "rounds" / "r1" / "items.json").write_text(json.dumps({"items": items}))
    second = {r["id"] for r in ev._round_chapters(3, "r2")}
    assert "m0:0" in first  # the pinned pilot case leads the first round
    assert not first & second  # and is not ranked again


def test_variant_e_adds_backup_only_under_chapters_that_have_one():
    chapters = [{"title": "Item 3A"}, {"title": "Item 3B"}]
    rows = [{"id": "u:0", "chapter_index": 0}, {"id": "u:1", "chapter_index": 1}]
    episode = {"agenda_text": AGENDA, "body": "Council", "published": "2026-11-01"}
    backups = {"u:1": {"text": "STAFF MEMO: Dirty materials recovery facility"}}
    (_sys, user) = ev.build_messages("e", episode, chapters, rows, None, backups)
    assert user["content"].count("First backup document") == 1
    assert user["content"].index("STAFF MEMO") > user["content"].index("Chapter id: u:1")
    (_sys, plain) = ev.build_messages("d", episode, chapters, rows, None, backups)
    assert "STAFF MEMO" not in plain["content"]


def test_route_override_moves_route_first_and_merges_params_in_process(monkeypatch):
    from citypods.compute import llm_policy

    model = "openrouter/nvidia/nemotron-3.5-super-vl:free"
    routes = llm_policy.ROUTE_CANDIDATES[model]
    monkeypatch.setitem(llm_policy.ROUTE_CANDIDATES, model, routes)
    target = routes[-1].route_id
    applied = ev.override_route(model, target, {"reasoning_effort": "low"})
    first = llm_policy.ROUTE_CANDIDATES[model][0]
    assert applied == {"route_id": target, "request_params": {"reasoning_effort": "low"}}
    assert first.route_id == target
    assert json.loads(first.request_params_json)["reasoning_effort"] == "low"
    assert len(llm_policy.ROUTE_CANDIDATES[model]) == len(routes)
    assert ev.override_route(model, None, None) is None


def _entry(*hard):
    return {
        "candidate": {},
        "flags": {"hard_failures": list(hard), "unchanged": False, "standard_overlong": False},
    }


def test_runtime_failures_ignore_gold_only_wrong_item():
    assert ev.runtime_failures(_entry("wrong_item")) == []
    assert ev.runtime_failures(_entry("clipped", "wrong_item")) == ["clipped"]
    assert ev.runtime_failures({"route_failure": True}) == ["route_failure"]
    assert ev.runtime_failures({"invalid": "ValueError"}) == ["invalid"]
    assert ev.runtime_failures(None) == ["missing"]


def test_chain_sends_failed_chapters_to_next_model_before_provider_title():
    first = {"u:0": _entry(), "u:1": _entry("evidence_unverified"), "u:2": {"invalid": "x"}}
    second = {"u:1": _entry(), "u:2": {"route_failure": True}}
    third = {"u:2": _entry("clipped")}
    out = ev.compose_chain([("a", first), ("b", second), ("c", third)], ["u:0", "u:1", "u:2"])
    assert out["chapters"]["u:0"]["source"] == "a"
    assert out["chapters"]["u:1"]["source"] == "b"
    assert out["chapters"]["u:2"]["source"] == "provider"  # only after every model failed it
    assert [t["model"] for t in out["chapters"]["u:2"]["tried"]] == ["a", "b", "c"]
    assert out["summary"]["provider_fallbacks"] == 1


def test_title_difference_separates_taste_from_substance():
    title_difference = ev.title_difference
    assert title_difference("Executive Session", "Executive session") == "cosmetic"
    assert title_difference("11501 & 11601 Timberland", "11501 and 11601 Timberland") == "cosmetic"
    assert title_difference("Gas Lease Report", "Gas Lease Report briefing") == "minor"
    assert title_difference("Agenda changes", "Changes to Council agenda") == "substantive"


def test_run_prompt_matches_the_variant():
    assert ev.effective_prompt("w", None) == ev.WINDOW_PROMPT_VERSION
    assert ev.effective_prompt("d", None) == ev.PROMPT_VERSION
    with pytest.raises(SystemExit):
        ev.effective_prompt("w", "titles-v2")
    with pytest.raises(SystemExit):
        ev.effective_prompt("d", ev.WINDOW_PROMPT_VERSION)
