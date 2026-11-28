"""Every LLM lane has a committed eval set or a dated, documented exemption (GH#1852).

`config/site_config.yml`'s `llm_lanes` is the registry of tasks a model can be admitted to.
`evals/coverage.yml` is the matching registry of task-level evaluation coverage: one entry per
lane, either an `evals/<purpose>/` directory or an explicit, dated exemption. The issue's point is
that a directory alone does not prove coverage, so this test checks only what a file can prove --
that no lane is forgotten. Gold provenance, holdout status and admission rules are inventoried in
review/11 and each eval README, not inferred here.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
SITE_CONFIG = ROOT / "config" / "site_config.yml"
COVERAGE = ROOT / "evals" / "coverage.yml"


def _lanes() -> dict[str, object]:
    site = yaml.safe_load(SITE_CONFIG.read_text(encoding="utf-8"))
    return site["llm_lanes"]


def _coverage() -> dict[str, dict[str, object]]:
    registry = yaml.safe_load(COVERAGE.read_text(encoding="utf-8"))
    return registry["lanes"]


def test_every_lane_has_a_coverage_entry_and_no_retired_lane_is_kept():
    lanes = set(_lanes())
    covered = set(_coverage())
    # A new lane must not ship unevaluated by omission; a removed lane must not leave a stale
    # entry that looks like coverage for a task nothing dispatches.
    assert lanes - covered == set(), f"llm_lanes without eval coverage: {sorted(lanes - covered)}"
    assert covered - lanes == set(), f"eval coverage for retired lanes: {sorted(covered - lanes)}"


def test_every_entry_is_either_an_eval_set_or_an_exemption():
    for lane, entry in _coverage().items():
        assert isinstance(entry, dict), lane
        assert ("eval_dir" in entry) != ("exempt" in entry), (
            f"{lane}: give exactly one of eval_dir or exempt"
        )


def test_a_mapped_eval_set_exists_and_documents_its_provenance():
    for lane, entry in _coverage().items():
        if "eval_dir" not in entry:
            continue
        eval_dir = str(entry["eval_dir"])
        assert eval_dir.startswith("evals/"), f"{lane}: eval_dir must live under evals/"
        assert (ROOT / eval_dir).is_dir(), f"{lane}: {eval_dir} does not exist"
        assert (ROOT / eval_dir / "README.md").is_file(), f"{lane}: {eval_dir} has no README.md"


def test_every_exemption_is_dated_and_explained_in_one_line():
    for lane, entry in _coverage().items():
        if "exempt" not in entry:
            continue
        exemption = entry["exempt"]
        assert isinstance(exemption, dict), lane
        assert set(exemption) == {"date", "reason"}, f"{lane}: exemption takes date and reason"
        # Raises ValueError (failing the test) on anything but an ISO date.
        dt.date.fromisoformat(str(exemption["date"]))
        reason = exemption["reason"]
        assert isinstance(reason, str), f"{lane}: exemption reason must be a string"
        reason = reason.strip()
        assert reason, f"{lane}: exemption has no reason"
        assert "\n" not in reason, f"{lane}: exemption reason must be one line"
