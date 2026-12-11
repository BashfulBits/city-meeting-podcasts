from scripts.judge_eval_cohort import PER_EPISODE, select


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
