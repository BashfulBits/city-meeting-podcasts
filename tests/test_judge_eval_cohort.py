from citypods.judging.tag_task import _evidence
from citypods.judging.tasks import EpisodeTexts
from scripts.judge_eval_cohort import (
    ADJUDICATORS,
    ADJUDICATORS_SINCE,
    ANCHORS,
    PER_EPISODE,
    SIBLINGS,
    _subject,
    duplicate_keys,
    llm_tag_rows,
    packets,
    select,
    window_variant,
)


def test_select_spreads_over_strata_and_caps_episodes():
    rows = [
        {"key": f"{src}-{i}", "source": src, "producer_model": None, "episode_uid": src}
        for src in ("a", "b")
        for i in range(20)
    ]
    picked = select(rows, 100)
    assert len(picked) == 2 * PER_EPISODE
    assert {r["source"] for r in select(rows, 2)} == {"a", "b"}
    assert picked == select(list(reversed(rows)), 100)


def _texts(title="Budget"):
    segments = [
        {"start": i * 10.0, "end": i * 10.0 + 10.0, "text": f"line {i} discussion"}
        for i in range(120)
    ]
    return EpisodeTexts(segments=segments, chapters=(("ch-1", title, 0.0, 1200.0),))


def _row(start, *, title="Budget", **changes):
    quote = f"line {int(start // 10)} discussion"
    # ``t`` stands for the copy early cohort rows carry.
    evidence = [{"where": "transcript", "quote": quote, "start": start, "t": start}]
    row = {
        "key": f"subj-{int(start)}|supported",
        "task": "tag",
        "question_id": "supported",
        "subject_id": f"subj-{int(start)}",
        "episode_uid": "ep",
        "group": None,
        "producer_model": "some/model",
        "tier": "T1",
        "payload": {"id": "parks", "chapter_id": "ch-1", "evidence": evidence},
        "evidence_digest": "d" * 64,
        "batch": "b",
    }
    # What the cohort froze: the production builder on the quote-centred window.
    row["evidence"] = _evidence(_subject(row), "T1", _texts(title)).text
    return {**row, **changes}


def test_window_variant_rebuilds_the_chapter_start_passage_and_flags_the_quote():
    far = window_variant(_row(600.0), _texts())
    assert far["variant"] == "chapter_start" and not far["same_text"]
    assert not far["quote_in_window"] and far["quote_in_cohort_window"]
    assert "line 60 discussion" not in far["evidence"] and "line 0 discussion" in far["evidence"]
    near = window_variant(_row(0.0), _texts())
    # Identical text is recorded as such, so it is not asked twice.
    assert near["quote_in_window"] and near["same_text"]


def test_window_variant_compares_only_the_window():
    # A chapter title that matches the quote does not count as the passage containing it.
    titled = "line 60 discussion"
    far = window_variant(_row(600.0, title=titled), _texts(titled))
    assert far["evidence"].count(titled) == 1 and not far["quote_in_window"]
    # Inputs that changed since the freeze would be measured too, so no copy is made.
    assert window_variant(_row(600.0), _texts("Renamed")) is None


def test_only_llm_tags_get_variants_and_their_packets_differ_from_the_cohort():
    row = _row(600.0)
    rule = _row(300.0, producer_model=None)
    assert llm_tag_rows([row, rule]) == [row]
    cohort = {p.recipe_hash for _, _, p in packets([row])}
    old = {p.recipe_hash for _, _, p in packets([window_variant(row, _texts())])}
    assert cohort and old and not cohort & old


def test_a_repeated_cohort_row_is_asked_once_per_packet_by_every_judge():
    first, other = _row(600.0), _row(900.0)
    cohort = [first, other, dict(first)]
    assert duplicate_keys(cohort) == [first["key"]]
    sent = list(packets(cohort))
    assert {model for model, _, _ in sent} >= {"karpo-9b-fp8", "qwen/qwen3.8-27b"}
    for model, _, packet in sent:
        qids = [item.qid for item in packet.items]
        assert len(qids) == len(set(qids)), model


def test_a_packet_answered_before_the_repeat_was_dropped_is_not_sent_again():
    class Everything:
        def __contains__(self, _):
            return True

    first = _row(600.0)
    cohort = [first, dict(first)]
    renamed = {(m, p.recipe_hash) for m, _, p in packets(cohort)}
    legacy = {(m, p.recipe_hash) for m, _, p in packets(cohort, Everything())}
    assert renamed and legacy and not renamed & legacy
    answered = {h for _, h in legacy}
    assert {(m, p.recipe_hash) for m, _, p in packets(cohort, answered)} == legacy
    # A packet without a repeat keeps its name either way.
    clean = {(m, p.recipe_hash) for m, _, p in packets([first])}
    assert clean == {(m, p.recipe_hash) for m, _, p in packets([first], answered)}


def test_old_window_copies_of_a_repeated_row_are_asked_once():
    first = _row(600.0)
    variant = window_variant(first, _texts())
    assert variant
    for model, _, packet in packets([variant, dict(variant)]):
        qids = [item.qid for item in packet.items]
        assert len(qids) == len(set(qids)), model


def test_two_questions_about_one_moment_keep_distinct_ids():
    from citypods.judging.backends import Item
    from citypods.judging.tasks import Evidence, task

    subject = _subject({**_row(600.0), "task": "moment"})
    evidence = Evidence("T1", "text", "d" * 64)
    qids = {
        Item(task("moment").question(name), "T1", evidence, (subject,), "routine").qid
        for name in ("supported", "publishable")
    }
    assert len(qids) == 2


def test_unanswered_items_are_resent_as_a_new_packet():
    from dataclasses import replace

    from scripts.judge_eval_cohort import unanswered

    first, other = _row(600.0), _row(900.0)
    model, _, packet = next(p for p in packets([first, other]) if len(p[2].items) == 2)
    key = f"{packet.items[0].subjects[0].subject_id}|{packet.items[0].question_id}"
    assert unanswered(packet, {}) == packet.items
    assert unanswered(packet, {key: {}}) == packet.items[1:]
    resent = replace(packet, items=packet.items[1:])
    assert resent.recipe_hash != packet.recipe_hash, model


def test_regrouped_leftovers_are_a_new_request_unlike_their_one_item_packets():
    from scripts.judge_eval_cohort import regroup

    rows = [_row(600.0), _row(900.0), _row(1200.0)]
    sent = [(m, j, p) for m, j, p in packets(rows) if m == "qwen/qwen3.8-27b"]
    model, judge, packet = sent[0]
    items = list(packet.items)
    assert len(items) >= 2
    # Only the last item was dropped: its one-item packet is a new recipe vs the full packet,
    # and asking for the same set again is the same recipe (so the caller can detect a repeat).
    single = list(regroup({("answers", model): (judge, items[-1:] * 2)}))
    assert len(single) == 1 and single[0][2] is True
    assert [i.qid for i in single[0][1][2].items] == [items[-1].qid]
    again = list(regroup({("answers", model): (judge, items[-1:])}))
    assert again[0][1][2].recipe_hash == single[0][1][2].recipe_hash


def test_unanswered_asks_each_question_once_even_if_the_old_packet_repeated_it():
    from dataclasses import replace

    from scripts.judge_eval_cohort import unanswered

    _, _, packet = next(p for p in packets([_row(600.0), _row(900.0)]) if len(p[2].items) == 2)
    twice = replace(packet, items=(*packet.items, packet.items[0]))
    assert unanswered(twice, {}) == packet.items


def test_a_stuck_one_item_packet_is_asked_again_beside_companions():
    from scripts.judge_eval_cohort import with_companions

    model, _, packet = next(p for p in packets([_row(600.0), _row(900.0)]) if len(p[2].items) == 2)
    one, other = packet.items
    from dataclasses import replace

    single = replace(packet, items=(one,))
    padded = with_companions(single, [one, other])
    assert [i.qid for i in padded.items] == [one.qid, other.qid]
    assert padded.recipe_hash != single.recipe_hash, model
    assert with_companions(single, [one]) is None


def test_karpo_tag_packets_do_not_change_when_moments_are_added():
    tags = [_row(600.0), _row(900.0), _row(1200.0)]
    moments = [{**_row(300.0), "task": "moment"}]

    def karpo(rows):
        return {p.recipe_hash for m, _, p in packets(rows) if m == "karpo-9b-fp8"}

    before = karpo(tags)
    after = karpo(tags + moments)
    assert before <= after and len(after) == len(before) + 1
    # Other judges still pack every question together.
    assert {m for m, _, _ in packets(tags + moments)} >= {"qwen/qwen3.8-27b", "karpo-9b-fp8"}


def test_adjudicators_are_asked_only_about_batches_since_the_second_set():
    def asked(batch):
        return {model: packet for model, _, packet in packets([_row(600.0, batch=batch)])}

    old = asked("2026-12-14T00:00:00+00:00")
    assert set(old) == {*ANCHORS, *SIBLINGS}
    new = asked(ADJUDICATORS_SINCE)
    assert set(new) == {*ANCHORS, *SIBLINGS, *ADJUDICATORS}
    assert {new[model].purpose for model in ADJUDICATORS} == {"judge:adjudicator"}
