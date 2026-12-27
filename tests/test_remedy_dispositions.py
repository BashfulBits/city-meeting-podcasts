"""Tests for source-scoped maintainer dispositions used by the unexpected-body remedy."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from citypods.remedy_dispositions import (
    blocking_disposition,
    label_key,
    load_dispositions,
    split_blocked_findings,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
FORT_WORTH = "6540eef2dc2e"
COMBINED_FIVE = (
    "Crime Control Prevention District, Fort Worth LDC, Central City LDC, "
    "Research & Innovation LGC, and Fort Worth HFC"
)


def _write_config(root: Path, entries: list[dict[str, str]]) -> None:
    path = root / "config" / "remedy_dispositions.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump({"version": 1, "dispositions": entries}, sort_keys=False),
        encoding="utf-8",
    )


def test_label_key_collapses_provider_duplication_and_punctuation() -> None:
    assert label_key(f"{COMBINED_FIVE} {COMBINED_FIVE}") == label_key(COMBINED_FIVE)
    assert label_key(
        "ESRI Redistricting Software Training ESRI Redistricting Software Training"
    ) == label_key("ESRI Redistricting Software Training")
    assert label_key("Mayor’s Task Force on Poverty") == label_key("Mayor's Task Force on Poverty")
    assert label_key("   ") == ""


def test_repository_dispositions_load_and_are_source_scoped() -> None:
    index = load_dispositions(REPO_ROOT)

    esri = index.latest(
        FORT_WORTH, "ESRI Redistricting Software Training ESRI Redistricting Software Training"
    )
    assert esri is not None
    assert esri.disposition == "assigned"
    assert esri.decided_at == date(2026, 12, 21)
    assert [
        entry.disposition
        for entry in index.history(FORT_WORTH, "ESRI Redistricting Software Training")
    ] == [
        "not_pursued",
        "assigned",
    ]

    combined = index.latest(FORT_WORTH, f"{COMBINED_FIVE} {COMBINED_FIVE}")
    assert combined is not None
    assert combined.disposition == "excluded"
    assert blocking_disposition(index, FORT_WORTH, COMBINED_FIVE) is combined
    excluded = index.latest(
        FORT_WORTH,
        "Fort Worth Business Plan Competition Finals Fort Worth Business Plan Competition Finals",
    )
    assert excluded is not None
    assert excluded.disposition == "excluded"
    assert (
        blocking_disposition(index, FORT_WORTH, "Fort Worth Business Plan Competition Finals")
        is excluded
    )
    assert blocking_disposition(index, FORT_WORTH, "ESRI Redistricting Software Training") is None
    assert (
        blocking_disposition(index, "other-source", "Fort Worth Business Plan Competition Finals")
        is None
    )

    not_pursued = blocking_disposition(index, FORT_WORTH, "Black History Month Program")
    assert not_pursued is not None
    assert not_pursued.disposition == "not_pursued"
    archive = blocking_disposition(index, "abbf5e25e078", "Addison Way")
    assert archive is not None
    assert archive.disposition == "archive_only"


def test_missing_disposition_file_means_no_history(tmp_path: Path) -> None:
    index = load_dispositions(tmp_path)
    assert index.history("s", "X") == ()
    assert blocking_disposition(index, "s", "X") is None


@pytest.mark.parametrize(
    "text",
    [
        "version: 2\ndispositions: []\n",
        "version: 1\ndispositions: []\nextra: true\n",
        "version: 1\ndispositions:\n"
        "- {source_key: s, body: X, disposition: maybe, decided_at: '2026-10-07', "
        "rationale: r, approval_ref: a}\n",
        "version: 1\ndispositions:\n"
        "- {source_key: s, body: X, disposition: excluded, decided_at: '2026-10-07', "
        "rationale: r}\n",
        "version: 1\ndispositions:\n"
        "- {source_key: s, body: X, disposition: excluded, decided_at: '2026-10-07', "
        "rationale: r, approval_ref: a}\n"
        "- {source_key: s, body: X, disposition: excluded, decided_at: '2026-10-07', "
        "rationale: r2, approval_ref: a}\n",
    ],
)
def test_malformed_dispositions_fail_loudly(tmp_path: Path, text: str) -> None:
    path = tmp_path / "config" / "remedy_dispositions.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_dispositions(tmp_path)


def test_latest_decision_wins_and_split_blocked_findings(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        [
            {
                "source_key": "s",
                "body": "Excluded Label",
                "disposition": "not_pursued",
                "decided_at": "2026-10-07",
                "rationale": "old",
                "approval_ref": "a",
            },
            {
                "source_key": "s",
                "body": "Excluded Label",
                "disposition": "excluded",
                "decided_at": "2026-12-21",
                "rationale": "new",
                "approval_ref": "b",
            },
            {
                "source_key": "s",
                "body": "Assigned Label",
                "disposition": "not_pursued",
                "decided_at": "2026-10-07",
                "rationale": "old",
                "approval_ref": "a",
            },
            {
                "source_key": "s",
                "body": "Assigned Label",
                "disposition": "assigned",
                "decided_at": "2026-12-21",
                "rationale": "new",
                "approval_ref": "b",
            },
        ],
    )
    index = load_dispositions(tmp_path)
    assert index.latest("s", "Excluded Label").rationale == "new"
    open_findings, blocked = split_blocked_findings(
        [
            {"unexpected_body": "Excluded Label"},
            {"unexpected_body": "Assigned Label"},
        ],
        index,
        "s",
    )
    assert [finding["unexpected_body"] for finding in open_findings] == ["Assigned Label"]
    assert blocked[0][0]["unexpected_body"] == "Excluded Label"
    assert blocked[0][1].disposition == "excluded"


def test_san_antonio_rule_skips_spanish_copies_and_leaves_english_bodies():
    from citypods.config import load_city_configs
    from citypods.records import source_key

    index = load_dispositions(REPO_ROOT)
    keys = {
        source_key(city)
        for city in load_city_configs(REPO_ROOT / "config", {})
        if city.city_entity == "san-antonio-tx"
    }
    assert len(keys) == 1
    key = keys.pop()
    for label in (
        "Comité de Gobierno",
        "Sesión A del Consejo de la Ciudad",
        "Junta de Ajuste en 2019-08-05 1:00 PM",
        "Community Health Committee Spanish",
        "Historic Compliance and Technical Advisory Board (CTAB) - Español",
    ):
        assert blocking_disposition(index, key, label) is not None, label
    for label in ("City Council A Session", "Governance Committee", "Board of Adjustment"):
        assert blocking_disposition(index, key, label) is None, label
    assert blocking_disposition(index, FORT_WORTH, "Comité de Gobierno") is None


def test_standing_rule_drops_later_recordings_and_yields_to_a_label_decision(tmp_path):
    from types import SimpleNamespace

    from citypods.audit import drop_decided_rows

    rule = {
        "source_key": "k",
        "pattern": "spanish$",
        "disposition": "excluded",
        "decided_at": "2026-12-26",
        "rationale": "English only",
        "approval_ref": "test",
    }
    assigned = {
        "source_key": "k",
        "body": "Arts Spanish",
        "disposition": "assigned",
        "decided_at": "2026-12-27",
        "rationale": "kept",
        "approval_ref": "test",
    }
    _write_config(tmp_path, [assigned])
    path = tmp_path / "config" / "remedy_dispositions.yml"
    path.write_text(path.read_text() + yaml.safe_dump({"rules": [rule]}))
    index = load_dispositions(tmp_path)
    later = SimpleNamespace(published=SimpleNamespace(date=lambda: date(2027, 6, 1)))
    rows = {
        "a": {"body": "Parks SPANISH", "episodes": [later]},
        "b": {"body": "Arts Spanish", "episodes": [later]},
    }
    assert set(drop_decided_rows(rows, index, "k")) == {"b"}


def test_rules_are_ordered_by_date_and_match_doubled_labels(tmp_path):
    base = {"source_key": "k", "pattern": "^council$", "rationale": "r", "approval_ref": "test"}
    newer = {**base, "disposition": "excluded", "decided_at": "2026-12-26"}
    older = {**base, "disposition": "archive_only", "decided_at": "2026-12-25"}
    _write_config(tmp_path, [])
    path = tmp_path / "config" / "remedy_dispositions.yml"
    path.write_text(path.read_text() + yaml.safe_dump({"rules": [newer, older]}))
    index = load_dispositions(tmp_path)
    assert blocking_disposition(index, "k", "Council Council").disposition == "excluded"


def test_san_antonio_excluded_programs_are_recorded():
    index = load_dispositions(REPO_ROOT)
    for label in (
        "Ceremonial - 12/07/11 (Audio)",
        "2009-2011 Council Swearing-In Ceremony",
        "City Council Inauguration on 2019-06-19 9:00 AM",
        "San Antonio 311 February 2015",
        "Special Live Q&A",
        "Test",
    ):
        assert blocking_disposition(index, "9a896aa4d045", label), label
    for label in ("City Council A Session", "Building Standards Board", "Testing Committee"):
        assert blocking_disposition(index, "9a896aa4d045", label) is None, label
