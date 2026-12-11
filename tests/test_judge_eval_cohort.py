from citypods.judging.tag_task import _evidence
from citypods.judging.tasks import EpisodeTexts
from scripts.judge_eval_cohort import (
    PER_EPISODE,
    _subject,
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
    near = window_variant(_row(10.0), _texts())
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
