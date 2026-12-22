from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

from citypods.compute import kaggle as kg
from citypods.compute.budget import reserve_if_available
from tests._cas_fake import MemCAS

PATH = Path(__file__).resolve().parents[1] / "scripts" / "compute" / "report_kaggle.py"
spec = importlib.util.spec_from_file_location("report_kaggle", PATH)
rk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rk)

NOW = datetime(2026, 12, 19, 12, tzinfo=UTC)
SITE = {
    "defaults": {
        "compute_backends": {
            "kaggle": {"budget": {"cycle": "weekly", "weekly_units": 108000, "reserve_units": 7200}}
        }
    }
}


def test_report_shows_the_weekly_ledger_and_recent_runs():
    store = MemCAS()
    item = kg.KaggleRunItem("austin", "a", "https://x/a", 7200.0, "r", "v", "w")
    run = kg.KaggleRun(
        run_id="run-abcdef",
        sha="s",
        owner="kaggle:run-abcdef",
        created_at="2026-12-19T00:00:00",
        deadline_at="d",
        stop_new_items_at="s",
        wall_budget_s=7200.0,
        status="harvested",
        items=[item],
        outcomes={"a": "adopted"},
        quota_seconds_used=5400.0,
    )
    kg.mutate_runs(store, lambda runs: runs.update({run.run_id: run}))
    assert reserve_if_available(
        store, run.owner, "kaggle", est=5400.0, cap=100000, max_inflight=1, cycle="2026-12-19"
    )

    report = rk.build_report(store, SITE, now=NOW)

    assert report["cycle"] == "2026-12-19" and report["used_units"] == 5400.0
    assert report["inflight"] == 1 and report["active_runs"] == 0
    assert report["recent_runs"][0]["outcomes"] == {"adopted": 1}
    text = rk.markdown(report)
    assert "1.50h" in text and "30.00h" in text and "run-abcdef" in text and "kernel wall" in text


def test_report_with_no_runs_says_so():
    report = rk.build_report(MemCAS(), SITE, now=NOW)
    assert report["recent_runs"] == [] and "no runs yet" in rk.markdown(report)
