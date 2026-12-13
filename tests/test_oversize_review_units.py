"""The scoring page maps a unit id to the transcript line the marker points at.

Unit ids are one-based (``u00001`` is the first unit). Reading the suffix as a list position showed
the *next* unit, whose text starts seconds later than the marker clock on the card.
"""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "evals" / "chapter-locator" / "manual-review-v2"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def review_server():
    return load("oversize_review_server")


@pytest.fixture(scope="module")
def scoring_sheet():
    return load("build_oversize_scoring_sheet")


def fake_units():
    return [SimpleNamespace(id=f"u{index:05d}") for index in range(1, 4)]


@pytest.fixture(params=["review_server", "scoring_sheet"])
def index_of(request):
    module = request.getfixturevalue(request.param)
    return module.unit_index


def test_unit_id_is_one_based(index_of):
    units = fake_units()
    assert index_of(units, "u00001") == 0
    assert index_of(units, "u00002") == 1
    assert index_of(units, "u00003") == 2


def test_unknown_or_mismatched_id_is_none(index_of):
    units = fake_units()
    assert index_of(units, "u00009") is None
    assert index_of(units, "") is None
    assert index_of(units, "x00002") is None
