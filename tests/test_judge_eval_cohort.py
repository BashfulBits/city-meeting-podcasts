from scripts.judge_eval_cohort import PER_EPISODE, select, timed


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


def test_timed_adapts_llm_tag_evidence_and_leaves_rule_evidence():
    llm = {"evidence": [{"chapter_id": "ch-1", "start": 12.5, "quote": "q"}]}
    adapted = timed(llm)
    assert adapted["chapter_id"] == "ch-1" and adapted["evidence"][0]["t"] == 12.5
    rule = {"evidence": [{"t": 3.0, "span": "x"}]}
    assert timed(rule) is rule
