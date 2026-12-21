"""The gold-set A/B kernel's pure helpers (the decoding itself needs a GPU and a model)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gold = _load("gold_ab_kernel_under_test", REPO / "workers" / "kaggle-asr" / "gold_ab.py")
driver = _load("kaggle_gold_ab_driver", REPO / "scripts" / "kaggle_gold_ab.py")


def _spec() -> dict:
    return {
        "quality": driver.QUALITY,
        "speed": driver.SPEED,
        "baseline": driver.BASELINE,
    }


def test_config_names_say_the_token_cap_even_when_it_is_the_default():
    assert gold.config_name(driver.BASELINE) == "int8_b8_mnt448"
    assert (
        gold.config_name({"compute_type": "float16", "batch_size": 16, "max_new_tokens": 256})
        == "float16_b16_mnt256"
    )


def test_the_job_matrix_is_quality_variants_plus_the_full_speed_grid_plus_one_repeat():
    jobs = gold.build_jobs(_spec())
    ids = [j["id"] for j in jobs]
    assert len(ids) == len(set(ids)) == 6 + 3 * 3 * 2 + 1
    assert sum(j["phase"] == "quality" for j in jobs) == 6
    assert {j["id"] for j in jobs if j["phase"] == "speed" and not j.get("repeat")} == {
        f"s_{c}_b{b}_mnt{m}"
        for c in ("int8", "float16", "int8_float16")
        for b in (4, 8, 16)
        for m in (448, 256)
    }
    assert [j["id"] for j in jobs if j.get("repeat")] == ["s_int8_b8_mnt448_repeat"]


def test_jobs_are_balanced_over_the_gpus_and_the_repeat_runs_last_on_the_other_one():
    jobs = gold.build_jobs(_spec())
    lanes = gold.assign_jobs(jobs, 2)
    assert sorted(j["id"] for lane in lanes for j in lane) == sorted(j["id"] for j in jobs)
    loads = [sum(gold.job_cost(j) for j in lane) for lane in lanes]
    assert abs(loads[0] - loads[1]) <= 8.0 + 2.0  # within one job's cost
    twin_lane = next(
        i for i, lane in enumerate(lanes) if any(j["id"] == "s_int8_b8_mnt448" for j in lane)
    )
    repeat_lane = 1 - twin_lane
    assert lanes[repeat_lane][-1]["id"] == "s_int8_b8_mnt448_repeat"
    assert gold.assign_jobs(jobs, 2) == lanes, "seeded: the same plan every time"


def test_window_text_keeps_words_whose_midpoint_is_inside_the_scored_window():
    words = [
        {"w": " before", "s": 9.0, "e": 9.8},
        {"w": " edge", "s": 9.9, "e": 10.5},  # midpoint 10.2: in
        {"w": " inside", "s": 12.0, "e": 12.4},
        {"w": " late", "s": 19.9, "e": 20.5},  # midpoint 20.2: out
    ]
    assert gold.window_text(words, [10.0, 20.0]) == "edge inside"


def test_speed_recordings_are_consecutive_clips_of_about_an_hour():
    clips = [273.0] * 40
    recordings = gold.plan_recordings(clips)
    assert len(recordings) == 2
    assert recordings[0] == list(range(13)) and recordings[1] == list(range(13, 26))
    assert sum(clips[i] for i in recordings[0]) >= gold.SPEED_RECORDING_SECONDS
    assert gold.plan_recordings([100.0, 100.0]) == [[0, 1]], "short sets still make one recording"


def test_an_explicit_job_list_is_used_as_given_with_distinct_names():
    spec = driver.spec("abc", "beam")
    jobs = gold.build_jobs(spec)
    ids = [j["id"] for j in jobs]
    assert len(ids) == len(set(ids)) == 10
    assert "s_int8_b8_mnt448_beam1" in ids and "q_int8_b8_mnt448_beam3" in ids
    assert "s_int8_b8_mnt448_flash" in ids and "s_int8_b8_mnt448_beam1_stage1" in ids
    assert [j["id"] for j in jobs if j.get("repeat")] == ["s_int8_b8_mnt448_repeat"]
    assert spec["stage_pip"] == {"1": [driver.CT2_NEXT]}
    # the default grid is unchanged by the new axes
    assert gold.config_name(driver.BASELINE) == "int8_b8_mnt448"


def test_pinned_jobs_keep_their_lane_and_order_and_get_unique_ids():
    spec = driver.spec("abc", "beamspeed")
    jobs = gold.build_jobs(spec)
    assert len({j["id"] for j in jobs}) == len(jobs) == 16
    stage0 = [j for j in jobs if not j.get("stage")]
    lanes = gold.assign_jobs(stage0, 2)
    assert [j["beam_size"] for j in lanes[0]] == [5, 1, 5, 1]
    assert [j["beam_size"] for j in lanes[1]] == [1, 5, 1, 5]
    assert all(j["phase"] == "speed" for j in jobs), "nothing else competes for the vCPUs"
