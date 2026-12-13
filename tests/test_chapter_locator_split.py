"""Offline tests for the GH#2651 time-window split (pure functions, default-off wiring)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import citypods.chapter_locator as cl
from citypods.chapter_jobs import build_locator_job
from citypods.chapter_locator import LocatorAgendaItem, LocatorAnchor, LocatorUnit
from citypods.chapter_locator_split import (
    SCORED_CEILING,
    SplitWindow,
    agenda_overhead_tokens,
    apply_judge_winners,
    apply_veto_winners,
    build_bundled_judge_decision,
    build_judge_messages,
    build_reduced_messages,
    build_split_part_messages,
    build_veto_chat_messages,
    build_veto_decision,
    collect_judge_conflicts,
    collect_veto_candidates,
    compact_unit_text,
    double_coverage_part_note,
    is_low_signal_unit,
    locator_split_enabled,
    merge_agreement_anchors,
    merge_part_anchors,
    merged_response_json,
    parse_chat_letters,
    parse_judge_reply,
    parse_part_anchors_tolerant,
    part_budget,
    plan_double_coverage_windows,
    plan_fixed_windows,
    plan_split_windows,
    reduce_locator_agenda,
    reduce_locator_units,
    removal_for_fixed_max,
    split_recipe_part,
    unit_token_cost,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import locator_split_recount as recount  # noqa: E402


def make_units(n: int = 400, step: float = 30.0, words: int = 40) -> list[LocatorUnit]:
    text = " ".join(["word"] * words)
    return [LocatorUnit(f"u{i + 1:05d}", i * step, i * step + step - 2, text) for i in range(n)]


AGENDA = [
    LocatorAgendaItem(index=i, title=f"Item {i}", evidence_text=f"Evidence {i}") for i in range(5)
]


def anchor(item, unit, *, conf=0.8, item_conf=None, boundary=None) -> LocatorAnchor:
    return LocatorAnchor(
        agenda_item_index=item,
        unit=unit,
        transition_quote="quote text",
        confidence=conf,
        rationale="r",
        item_confidence=item_conf,
        boundary_confidence=boundary,
    )


def plan(units, budget=None):
    over = agenda_overhead_tokens(AGENDA, units)
    total = sum(unit_token_cost(u) for u in units)
    return plan_split_windows(
        units, budget=budget or int(total / 3) + over + 1500, agenda_tokens=over
    )


def test_default_on_and_opt_out(monkeypatch):
    monkeypatch.delenv("CITYPODS_LOCATOR_SPLIT", raising=False)
    assert locator_split_enabled() is True
    monkeypatch.setenv("CITYPODS_LOCATOR_SPLIT", "0")
    assert locator_split_enabled() is False


def test_part_budget_is_scored_ceiling_bounded():
    assert part_budget(650_738) == SCORED_CEILING == 191_294
    assert part_budget(100_000) == 100_000


def test_fitting_transcript_is_one_window():
    units = make_units(5)
    windows = plan_split_windows(units, budget=100_000, agenda_tokens=500)
    assert len(windows) == 1 and windows[0].cut_before is None and windows[0].cut_after is None


def test_windows_fit_cover_everything_and_overlap():
    units = make_units()
    windows = plan(units)
    assert len(windows) >= 3
    assert windows[0].first == 0 and windows[-1].last == len(units)
    for left, right in zip(windows, windows[1:], strict=False):
        assert right.first < left.last  # overlap, never a gap
        assert left.cut_after == right.cut_before
        # 300 s overlap centred on the cut: 150 s each side
        assert units[right.first].start >= right.cut_before - 150 - 30
        assert units[left.last - 1].start <= left.cut_after + 150 + 30
    budget_cap = sum(unit_token_cost(u) for u in units) / 3 + 1500
    for window in windows:
        assert sum(unit_token_cost(u) for u in window.units(units)) <= budget_cap


def test_cut_snaps_to_longest_gap():
    units = make_units()
    # widen one gap near the ideal middle so the cut must land on it
    ideal = plan_split_windows(
        units, budget=int(sum(map(unit_token_cost, units)) / 2) + 3000, agenda_tokens=500
    )
    cut = ideal[0].cut_after
    idx = next(i for i, u in enumerate(units) if u.start == cut)
    shifted = list(units)
    shifted[idx - 2] = LocatorUnit(
        units[idx - 2].id, units[idx - 2].start, units[idx - 2].start + 1, units[idx - 2].text
    )
    again = plan_split_windows(
        shifted, budget=int(sum(map(unit_token_cost, shifted)) / 2) + 3000, agenda_tokens=500
    )
    assert again[0].cut_after == shifted[idx - 1].start


def test_budget_without_room_rejected():
    with pytest.raises(ValueError, match="no room"):
        plan_split_windows(make_units(5), budget=100, agenda_tokens=500)


def test_part_messages_keep_global_ids_full_agenda_and_note():
    units = make_units()
    windows = plan(units)
    window = windows[1]
    system, user = build_split_part_messages(AGENDA, units, window)
    payload = json.loads(user["content"])
    assert [a["index"] for a in payload["agenda_items"]] == [0, 1, 2, 3, 4]
    ids = [u["id"] for u in payload["transcript_units"]]
    assert ids == [u.id for u in window.units(units)] and ids[0] != "u00001"
    assert f"part {window.part} of {window.parts}" in system["content"]
    assert "overlap with the previous part" in system["content"]
    assert "overlap with the next part" in system["content"]
    first = build_split_part_messages(AGENDA, units, windows[0])[0]["content"]
    assert "previous part" not in first


def part(k, n, first, last, units, before, after):
    return SplitWindow(
        k, n, first, last, units[first].start, units[last - 1].end, before, after, 300.0
    )


def two_parts(units):
    # cut at u00201; part 1 = u1..u211, part 2 = u191..u400
    cut = units[200].start
    return (part(1, 2, 0, 211, units, None, cut), part(2, 2, 190, 400, units, cut, None))


def merge(parts_with_anchors, units):
    return merge_part_anchors(parts_with_anchors, agenda_item_count=5, units=units)


def test_single_candidates_pass_through_sorted():
    units = make_units()
    p1, p2 = two_parts(units)
    result = merge(
        [(p1, [anchor(1, units[50]), anchor(0, units[10])]), (p2, [anchor(2, units[300])])], units
    )
    assert [a.agenda_item_index for a in result.anchors] == [0, 1, 2]
    assert result.conflicts == ()


def test_same_boundary_tie_on_distance_uses_boundary_confidence():
    units = make_units()
    p1, p2 = two_parts(units)
    unit = units[196]  # 120 s before the cut: equal edge distance in both parts
    result = merge(
        [(p1, [anchor(0, unit, boundary=0.5)]), (p2, [anchor(0, unit, boundary=0.9)])], units
    )
    assert len(result.anchors) == 1
    assert result.conflicts[0].reason == "same-boundary" and result.conflicts[0].part == 1


def test_same_boundary_edge_distance_beats_confidence():
    units = make_units()
    unit = units[102]  # t=3060
    wide = SplitWindow(1, 2, 0, 111, 0.0, 3400.0, None, 3000.0, 300.0)
    narrow = SplitWindow(2, 2, 90, 400, 2700.0, 12000.0, 3000.0, 3070.0, 300.0)
    # wide sees the unit 60 s from its cut; narrow sees it 10 s from its second cut
    result = merge_part_anchors(
        [(wide, [anchor(0, unit, conf=0.2)]), (narrow, [anchor(0, unit, conf=0.99)])],
        agenda_item_count=5,
        units=units,
    )
    assert result.conflicts[0].part == 2  # the narrow part is nearer a cut, so it loses


def test_different_locations_highest_item_confidence_away_from_cut():
    units = make_units()
    p1, p2 = two_parts(units)
    far_early = units[20]  # part 1, far from the cut
    far_late = units[350]  # part 2, far from the cut
    near_cut = units[199]  # within 120 s of the cut, highest confidence
    result = merge(
        [
            (p1, [anchor(0, far_early, item_conf=0.6), anchor(1, near_cut, item_conf=0.9)]),
            (p2, [anchor(0, far_late, item_conf=0.7)]),
        ],
        units,
    )
    chosen = {a.agenda_item_index: a.unit.id for a in result.anchors}
    assert chosen[0] == far_late.id
    assert result.conflicts[0].reason == "different-location"
    assert (result.conflicts[0].agenda_item_index, result.conflicts[0].unit_id) == (0, far_early.id)


def test_different_locations_all_near_cut_takes_earliest():
    units = make_units()
    p1, p2 = two_parts(units)
    early, late = units[196], units[204]  # 240 s apart, each exactly 120 s from the cut
    result = merge(
        [(p1, [anchor(0, early, item_conf=0.2)]), (p2, [anchor(0, late, item_conf=0.99)])], units
    )
    assert result.anchors[0].unit.id == early.id


def test_collision_on_one_unit_is_set_aside_not_fatal():
    units = make_units()
    only = SplitWindow(1, 1, 0, 400, 0.0, 12000.0, None, None, 300.0)
    result = merge_part_anchors(
        [(only, [anchor(0, units[30]), anchor(1, units[30]), anchor(2, units[60])])],
        agenda_item_count=5,
        units=units,
    )
    assert [a.agenda_item_index for a in result.anchors] == [2]
    assert result.unit_collisions[0].agenda_item_indices == (0, 1)


def test_missing_part_rejected():
    units = make_units()
    p1, _ = two_parts(units)
    with pytest.raises(ValueError, match="every split part"):
        merge([(p1, [])], units)


def test_out_of_window_unit_fails_part_validation():
    units = make_units()
    p1, _ = two_parts(units)
    body = json.dumps(
        {
            "anchors": [
                {
                    "agenda_item_index": 0,
                    "unit_id": units[300].id,
                    "transition_quote": "quote text",
                    "confidence": 0.5,
                    "rationale": "r",
                }
            ]
        }
    )
    with pytest.raises(ValueError, match="unknown locator unit"):
        cl.validate_locator_response_partial(body, agenda_item_count=5, units=p1.units(units))


def test_merge_result_is_ordinary_locator_response():
    units = make_units()
    p1, p2 = two_parts(units)
    result = merge(
        [(p1, [anchor(0, units[10], item_conf=0.7, boundary=0.6)]), (p2, [anchor(1, units[250])])],
        units,
    )
    again = cl.validate_locator_response_partial(
        merged_response_json(result.anchors), agenda_item_count=5, units=units
    )
    assert [a.unit.id for a in again.anchors] == [a.unit.id for a in result.anchors]


def _artifact():
    from citypods.chapter_artifacts import AgendaCandidate, AgendaCandidatesArtifact

    items = tuple(
        AgendaCandidate(
            index=i,
            title=f"Item {i}",
            status="accepted",
            kind="substantive_action",
            line_start=1,
            line_end=1,
            evidence_text=f"Evidence {i}",
        )
        for i in range(2)
    )
    return AgendaCandidatesArtifact(
        episode_uid="e1", source_hash="h", model="m", prompt_version="p", recipe="r", items=items
    )


def test_recipe_key_only_on_split_parts():
    units = make_units(20)
    agenda = _artifact()
    common = dict(episode_uid="e1", agenda=agenda, transcript_hash="t")
    plain_a = build_locator_job(units=units, **common)
    plain_b = build_locator_job(units=units, **common)
    assert plain_a.recipe_hash == plain_b.recipe_hash
    w = SplitWindow(1, 2, 0, 10, units[0].start, units[9].end, None, units[9].start, 300.0)
    split = build_locator_job(units=units, split_window=w, split_part_budget=191_294, **common)
    assert split.recipe_hash != plain_a.recipe_hash
    w2 = SplitWindow(2, 2, 5, 20, units[5].start, units[19].end, units[9].start, None, 300.0)
    other = build_locator_job(units=units, split_window=w2, split_part_budget=191_294, **common)
    assert other.recipe_hash != split.recipe_hash
    assert split_recipe_part(w, part_budget_tokens=191_294)["scheme"] == "time-window-v1"
    with pytest.raises(ValueError, match="split_part_budget"):
        build_locator_job(units=units, split_window=w, **common)


def test_routing_version_unchanged():
    assert cl.LOCATOR_ROUTING_VERSION == "size-split-v1"


def test_recount_histogram_and_agenda_mapping():
    cap = 1000
    report = recount.histogram([100, 191, 500, 1000, 1001, 2500, 4000], cap, scored=200)
    assert report["over_cap"] == 3 and report["largest"] == 4000
    assert sum(report["bands"].values()) == 7
    record = {
        "generated_agenda_candidates": {
            "locator_status": "pending",
            "items": [
                {"index": 0, "status": "accepted", "title": "A", "evidence_text": "e"},
                {"index": 1, "status": "rejected", "title": "B", "evidence_text": "e"},
            ],
        }
    }
    assert [i.index for i in recount.agenda_items(record)] == [0]
    assert recount.pending(record) and not recount.pending(
        {"generated_agenda_candidates": {"locator_status": "completed"}}
    )


def test_uneven_density_fits_by_actual_window_cost():
    # Costs 900/30/900/30/900 with capacity 1000: average-density math rejected this, but cuts
    # between the heavy units give windows of 930/960/930 tokens.
    def unit(i, start, chars):
        return LocatorUnit(f"u{i:05d}", start, start + 1, "x" * chars)

    units = [
        unit(1, 0, 3400),
        unit(2, 200, 40),
        unit(3, 400, 3400),
        unit(4, 600, 40),
        unit(5, 800, 3400),
    ]
    costs = [unit_token_cost(u) for u in units]
    capacity = 1000
    windows = plan_split_windows(
        units, budget=capacity + 400, agenda_tokens=0, overlap_s=300.0, snap_s=0.0
    )
    assert len(windows) >= 3
    for w in windows:
        assert sum(costs[w.first : w.last]) <= capacity


def test_r_compact_unit_text_collapses_asr_noise():
    assert compact_unit_text("  HELLO,\n   WORLD.  \n  UM,  AH. ") == "HELLO, WORLD. UM, AH."


def test_r_boilerplate_matches_procedure_not_substance():
    assert is_low_signal_unit("WE PLEDGE ALLEGIANCE TO THE FLAG.")
    assert is_low_signal_unit("WE WILL NOW TAKE ROLL CALL FOR THE RECORD.")
    # Recess/adjourn are KEPT: bb56b844c811808e gold sits on an adjourn
    # announcement, so the drop set stays pledge + roll call only.
    assert not is_low_signal_unit("WE ARE IN RECESS FOR TEN MINUTES.")
    assert not is_low_signal_unit("I MOVE WE ADJOURN THE MEETING.")
    # Minutes approvals are KEPT: gold chapters include them (9d84 u00770,
    # b025 u00059), so the regex must not match approval-of-minutes units.
    assert not is_low_signal_unit("I MOVE TO APPROVE THE MINUTES OF MAY 15.")
    # Short filler and short transitions are KEPT: gold boundaries sit on
    # units like these (149e18205b342017 lost 7 of 17 gold units to the
    # retired length rule), so length is never a drop criterion.
    assert not is_low_signal_unit("UM.")
    assert not is_low_signal_unit("Thank you.")
    assert not is_low_signal_unit("Appreciate it.")
    assert not is_low_signal_unit("3.4, Mr.")
    assert not is_low_signal_unit("CALL TO ORDER, WE HAVE A QUORUM PRESENT TODAY.")
    assert not is_low_signal_unit(
        "THE MOBILITY BOND BRIEFING COVERS THE 2012 TO 2020 PROGRAM STATUS."
    )


def test_r_reduce_agenda_drops_only_cues():
    items = [
        LocatorAgendaItem(
            index=0,
            title="Call to Order",
            evidence_text="CALL TO ORDER line",
            locator_cues=("Call to Order", "CALL TO ORDER line"),
            display_ref="1.",
        )
    ]
    reduced = reduce_locator_agenda(items)
    assert reduced[0].locator_cues == ()
    assert reduced[0].title == "Call to Order"
    assert reduced[0].evidence_text == "CALL TO ORDER line"
    assert reduced[0].display_ref == "1."


def r_units() -> list[LocatorUnit]:
    texts = [
        "CALL TO ORDER, WE HAVE A QUORUM PRESENT TODAY.",
        "UM.",
        "WE PLEDGE ALLEGIANCE TO THE FLAG OF OUR CITY.",
        "THE MOBILITY BOND BRIEFING COVERS THE 2012 TO 2020 PROGRAM STATUS.",
        "WE ARE IN RECESS FOR TEN MINUTES NOW.",
        "THE BRIEFING CONTINUES WITH PROJECT TIMELINES AND COST ESTIMATES.",
    ]
    # 700 s apart so only the first unit sits inside the 600 s opening window.
    return [LocatorUnit(f"u{i + 1:05d}", i * 700.0, i * 700.0 + 5, t) for i, t in enumerate(texts)]


def test_r_reduce_keeps_opening_drops_low_signal():
    units = r_units()
    kept = reduce_locator_units(units, keep_fraction=0.75, keep_opening_s=600.0)
    # Only the pledge (u00003) drops below 1.0; recess (u00005) is kept since
    # gold can sit on adjourn/recess announcements. R-1.0 keeps everything.
    assert [u.id for u in kept] == ["u00001", "u00002", "u00004", "u00005", "u00006"]
    assert [u.id for u in reduce_locator_units(units, keep_fraction=1.0)] == [u.id for u in units]


def test_r_reduce_opening_wins_when_it_exceeds_budget():
    units = r_units()
    kept = reduce_locator_units(units, keep_fraction=0.1, keep_opening_s=600.0)
    assert [u.id for u in kept] == ["u00001"]


def test_r_reduce_stride_is_deterministic_and_ordered():
    units = make_units(20)
    first = reduce_locator_units(
        units, keep_fraction=0.5, drop_low_signal=False, keep_opening_s=0.0
    )
    second = reduce_locator_units(
        units, keep_fraction=0.5, drop_low_signal=False, keep_opening_s=0.0
    )
    assert [u.id for u in first] == [u.id for u in second]
    assert [u.id for u in first] == sorted(u.id for u in first)
    assert len(first) == 10 and first[0].id == "u00001"


def test_r_reduce_rejects_bad_fraction_and_empty():
    with pytest.raises(ValueError, match="keep_fraction"):
        reduce_locator_units(make_units(5), keep_fraction=0.0)
    with pytest.raises(ValueError, match="empty"):
        reduce_locator_units([], keep_fraction=0.5)


def test_r_removal_for_fixed_max():
    assert removal_for_fixed_max(100_000, 200_000) == 0.0
    assert removal_for_fixed_max(100_000, 100_000) == 0.0
    assert removal_for_fixed_max(200_000, 100_000) == pytest.approx(0.5)
    with pytest.raises(ValueError, match="positive"):
        removal_for_fixed_max(0, 100_000)


def test_r_reduced_messages_validate_against_reduced_units():
    units = r_units()
    agenda = [
        LocatorAgendaItem(
            index=0,
            title="Bond briefing",
            evidence_text="bond program status",
            locator_cues=("Bond briefing", "bond program status"),
        )
    ]
    system, user = build_reduced_messages(agenda, units, keep_fraction=0.75)
    payload = json.loads(user["content"])
    assert payload["agenda_items"][0]["locator_cues"] == []
    ids = [u["id"] for u in payload["transcript_units"]]
    assert ids == ["u00001", "u00002", "u00004", "u00005", "u00006"]
    assert "pledge" not in user["content"].lower()
    assert system["content"]
    reduced = reduce_locator_units(units, keep_fraction=1.0)
    body = json.dumps(
        {
            "anchors": [
                {
                    "agenda_item_index": 0,
                    "unit_id": reduced[1].id,
                    "transition_quote": "quote text",
                    "confidence": 0.9,
                    "rationale": "r",
                }
            ]
        }
    )
    anchors = cl.validate_locator_response_partial(body, agenda_item_count=1, units=reduced)
    assert [a.unit.id for a in anchors.anchors] == [reduced[1].id]
    with pytest.raises(ValueError, match="unknown locator unit"):
        cl.validate_locator_response_partial(body, agenda_item_count=1, units=units[:1])


def test_s4_windows_are_four_overlapping_global_id_parts():
    from citypods.chapter_locator_split import plan_fixed_windows

    units = make_units(300)
    windows = plan_fixed_windows(units, 4, overlap_s=300.0)
    assert len(windows) == 4
    assert windows[0].first == 0 and windows[-1].last == len(units)
    for left, right in zip(windows, windows[1:], strict=False):
        assert right.first < left.last
        assert left.cut_after == right.cut_before


def test_judge_conflicts_only_for_far_apart_anchors():
    from citypods.chapter_locator_split import plan_fixed_windows

    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    far = collect_judge_conflicts(
        [(windows[0], [anchor(0, units[10])]), (windows[1], [anchor(0, units[250])])]
    )
    assert len(far) == 1 and far[0].agenda_item_index == 0
    same = collect_judge_conflicts(
        [(windows[0], [anchor(1, units[140])]), (windows[1], [anchor(1, units[142])])]
    )
    assert same == []


def test_judge_messages_list_candidates_and_keep_global_ids():
    from citypods.chapter_locator_split import plan_fixed_windows

    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    conflicts = collect_judge_conflicts(
        [(windows[0], [anchor(0, units[10])]), (windows[1], [anchor(0, units[250])])]
    )
    system, user = build_judge_messages(AGENDA, units, conflicts[0], context_units=4)
    assert "Judge task" in system["content"]
    assert units[10].id in system["content"] and units[250].id in system["content"]
    payload = json.loads(user["content"])
    ids = [u["id"] for u in payload["transcript_units"]]
    assert units[10].id in ids and units[250].id in ids


def test_bundled_judge_one_call_many_items_with_probs():
    from citypods.chapter_locator_split import plan_fixed_windows

    units = make_units(300)
    windows = plan_fixed_windows(units, 4, overlap_s=300.0)
    conflicts = collect_judge_conflicts(
        [
            (windows[0], [anchor(0, units[10]), anchor(1, units[12])]),
            (windows[2], [anchor(0, units[200])]),
            (windows[3], [anchor(1, units[270]), anchor(2, units[275])]),
            (windows[1], [anchor(2, units[100])]),
        ]
    )
    assert [c.agenda_item_index for c in conflicts] == [0, 1, 2]
    body, lookup = build_bundled_judge_decision(AGENDA, units, conflicts, context_units=4)
    assert set(body["questions"]) == {"item-0", "item-1", "item-2"}
    assert all(q["type"] == "choice" for q in body["questions"].values())
    assert set(lookup["item-0"]["options"]) == {"A", "B"}
    answers = {
        "item-0": {"choice": "B", "probabilities": {"A": 0.2, "B": 0.8}, "confidence": 0.8},
        "item-1": {"choice": "A", "probabilities": {"A": 0.6, "B": 0.4}, "confidence": 0.6},
        "item-2": {"choice": "B", "probabilities": {"A": 0.3, "B": 0.7}},
    }
    winners = parse_judge_reply(answers, lookup)
    assert winners[0]["unit_id"] == units[200].id
    assert winners[0]["probabilities"] == {"A": 0.2, "B": 0.8}
    judged = apply_judge_winners(
        [
            (windows[0], [anchor(0, units[10]), anchor(1, units[12])]),
            (windows[2], [anchor(0, units[200])]),
            (windows[3], [anchor(1, units[270]), anchor(2, units[275])]),
            (windows[1], [anchor(2, units[100])]),
        ],
        winners,
        agenda_item_count=5,
        units=units,
    )
    picked = {a.agenda_item_index: a.unit.id for a in judged.anchors}
    assert picked[0] == units[200].id
    assert picked[1] == units[12].id
    assert any(c.reason == "judge-choice" for c in judged.conflicts)


def test_bundled_judge_rejects_empty_and_bad_letters():
    units = make_units(50)
    with pytest.raises(ValueError, match="no conflicts"):
        build_bundled_judge_decision(AGENDA, units, [])
    _, lookup = build_bundled_judge_decision(
        AGENDA,
        units,
        collect_judge_conflicts(
            [
                (part(1, 2, 0, 30, units, None, 600.0), [anchor(0, units[5])]),
                (part(2, 2, 20, 50, units, 600.0, None), [anchor(0, units[40])]),
            ]
        ),
        context_units=2,
    )
    assert parse_judge_reply({"item-0": {"choice": "Z"}}, lookup) == {}
    assert parse_judge_reply({}, lookup) == {}


def tolerant_body(*rows):
    return json.dumps({"anchors": [dict(r) for r in rows]})


def tolerant_row(item, unit_id):
    return {
        "agenda_item_index": item,
        "unit_id": unit_id,
        "transition_quote": "quote text",
        "confidence": 0.7,
        "rationale": "r",
    }


def test_tolerant_parse_drops_out_of_window_keeps_rest():
    units = make_units()
    p1, _ = two_parts(units)
    window_units = p1.units(units)
    body = tolerant_body(tolerant_row(0, window_units[10].id), tolerant_row(1, units[300].id))
    validation, dropped = parse_part_anchors_tolerant(body, agenda_item_count=5, units=window_units)
    assert [a.agenda_item_index for a in validation.anchors] == [0]
    assert dropped == [
        {
            "agenda_item_index": 1,
            "unit_id": units[300].id,
            "reason": "out-of-window-unit",
        }
    ]


def test_tolerant_parse_empty_survivors_is_valid():
    units = make_units()
    p1, _ = two_parts(units)
    window_units = p1.units(units)
    body = tolerant_body(tolerant_row(2, units[350].id))
    validation, dropped = parse_part_anchors_tolerant(body, agenda_item_count=5, units=window_units)
    assert validation.anchors == []
    assert len(dropped) == 1


def test_tolerant_parse_strict_errors_still_raise():
    units = make_units()
    p1, _ = two_parts(units)
    window_units = p1.units(units)
    dup = tolerant_body(tolerant_row(0, window_units[5].id), tolerant_row(0, window_units[6].id))
    with pytest.raises(ValueError, match="duplicate agenda item"):
        parse_part_anchors_tolerant(dup, agenda_item_count=5, units=window_units)
    with pytest.raises(ValueError):
        parse_part_anchors_tolerant("not json", agenda_item_count=5, units=window_units)
    # A fully in-window response never drops anything.
    clean = tolerant_body(tolerant_row(0, window_units[5].id))
    validation, dropped = parse_part_anchors_tolerant(
        clean, agenda_item_count=5, units=window_units
    )
    assert dropped == [] and len(validation.anchors) == 1


def test_double_coverage_every_interior_unit_twice():
    units = make_units(200, step=30.0)
    windows = plan_double_coverage_windows(units, 4)
    assert len(windows) == 4
    assert windows[0].first == 0 and windows[-1].last == len(units)
    counts = [0] * len(units)
    for window in windows:
        for index in range(window.first, window.last):
            counts[index] += 1
    # Meeting edges are covered once; every interior unit twice.
    assert counts[0] == 1 and counts[-1] == 1
    middle = counts[windows[1].first : windows[-2].last]
    assert middle and all(c == 2 for c in middle)
    assert "same transcript section" in double_coverage_part_note(windows[1])


def test_double_coverage_single_and_reject():
    units = make_units(10)
    (only,) = plan_double_coverage_windows(units, 1)
    assert (only.first, only.last) == (0, len(units))
    with pytest.raises(ValueError, match="parts must be"):
        plan_double_coverage_windows(units, 0)
    with pytest.raises(ValueError, match="parts must be"):
        plan_double_coverage_windows(units, 11)


def test_veto_singleton_is_two_option_accept_or_drop():
    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    pending = collect_veto_candidates(
        [(windows[0], [anchor(0, units[10])])], include_singletons=True
    )
    assert len(pending) == 1
    body, lookup = build_veto_decision(AGENDA, units, pending, context_units=2)
    assert set(body["questions"]["item-0"]["criteria"]) == {"A", "B"}
    assert lookup["item-0"]["options"] == {"A": units[10].id, "B": None}
    # Judge accepts the candidate.
    winners = parse_judge_reply(
        {"item-0": {"choice": "A", "probabilities": {"A": 0.9, "B": 0.1}}}, lookup
    )
    kept = apply_veto_winners(
        [(windows[0], [anchor(0, units[10])])],
        winners,
        agenda_item_count=5,
        units=units,
    )
    assert [a.agenda_item_index for a in kept.anchors] == [0]
    # Judge vetoes it: the item drops with a veto reason.
    vetoed = apply_veto_winners(
        [(windows[0], [anchor(0, units[10])])],
        parse_judge_reply({"item-0": {"choice": "B"}}, lookup),
        agenda_item_count=5,
        units=units,
    )
    assert vetoed.anchors == []
    assert vetoed.conflicts[0].reason == "judge-veto"


def test_veto_multi_candidate_none_escape_and_fallback():
    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    group = [(windows[0], [anchor(0, units[10])]), (windows[1], [anchor(0, units[250])])]
    pending = collect_veto_candidates(group)
    assert len(pending) == 1 and len(pending[0].candidates) == 2
    body, lookup = build_veto_decision(AGENDA, units, pending, context_units=2)
    assert set(lookup["item-0"]["options"]) == {"A", "B", "C"}
    # NONE drops the item instead of forcing the least wrong pick.
    dropped = apply_veto_winners(
        group,
        parse_judge_reply({"item-0": {"choice": "C"}}, lookup),
        agenda_item_count=5,
        units=units,
    )
    assert dropped.anchors == []
    # No usable winner falls back to the code rule.
    fallback = apply_veto_winners(group, {}, agenda_item_count=5, units=units)
    assert [a.agenda_item_index for a in fallback.anchors] == [0]
    with pytest.raises(ValueError, match="no conflicts"):
        build_veto_decision(AGENDA, units, [], context_units=2)


def test_merge_agreement_keeps_agreed_lists_rest():
    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    agreed = [(windows[0], [anchor(0, units[140]), anchor(1, units[20])])]
    agreed += [(windows[1], [anchor(0, units[142])])]
    result, pending = merge_agreement_anchors(agreed, agenda_item_count=5, units=units)
    assert [a.agenda_item_index for a in result.anchors] == [0]
    assert [c.agenda_item_index for c in pending] == [1]
    assert len(pending[0].candidates) == 1


def test_veto_agreement_variant_judges_singletons():
    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    parts = [(windows[0], [anchor(0, units[10])]), (windows[1], [anchor(0, units[250])])]
    # Default: the lone claim is trusted, only the far-apart pair is judged.
    assert [c.agenda_item_index for c in collect_veto_candidates(parts)] == [0]
    single = [(windows[0], [anchor(1, units[20])])]
    assert collect_veto_candidates(single) == []
    # Agreement-trust variant: every unproven item becomes an A-vs-NONE question.
    pending = collect_veto_candidates(single, include_singletons=True)
    assert [c.agenda_item_index for c in pending] == [1]
    body, lookup = build_veto_decision(AGENDA, units, pending, context_units=2)
    assert set(lookup["item-1"]["options"]) == {"A", "B"}
    assert "NONE" in body["questions"]["item-1"]["instructions"]


def test_veto_chat_messages_and_letter_parse():
    units = make_units(300)
    windows = plan_fixed_windows(units, 2, overlap_s=300.0)
    pending = collect_veto_candidates(
        [(windows[0], [anchor(0, units[10])])], include_singletons=True
    )
    body, lookup = build_veto_decision(AGENDA, units, pending, context_units=2)
    messages = build_veto_chat_messages(body)
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "item-0" in messages[1]["content"]
    assert "NONE" in messages[1]["content"]
    # Fenced JSON reply, a nested choice object, and prose fallback all parse.
    fenced = '```json\n{"item-0": "B"}\n```'
    assert parse_chat_letters(fenced) == {"item-0": {"choice": "B"}}
    assert parse_chat_letters('{"item-0": {"choice": "a"}}') == {"item-0": {"choice": "A"}}
    assert parse_chat_letters("Answer: item-0: B") == {"item-0": {"choice": "B"}}
    assert parse_chat_letters("no letters here") == {}
    # The letters feed the normal veto path: B is NONE, so the item drops.
    winners = parse_judge_reply(parse_chat_letters(fenced), lookup)
    assert winners[0]["unit_id"] is None
    dropped = apply_veto_winners(
        [(windows[0], [anchor(0, units[10])])],
        winners,
        agenda_item_count=5,
        units=units,
    )
    assert dropped.anchors == []
