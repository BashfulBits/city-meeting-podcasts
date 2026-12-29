"""Live contract for the quality catalog used by provider reconciliation."""

import os
from pathlib import Path

import pytest
import requests
import yaml

from citypods.compute.llm_lanes import load_lanes
from citypods.provider_catalog.quality import AA_KEY_ENV, fetch_quality_index
from citypods.provider_catalog.reconcile import lane_incumbent_scores, production_floor

pytestmark = pytest.mark.live

LIMITS_PATH = Path(__file__).resolve().parents[2] / "config" / "provider_limits.yml"


def test_artificial_analysis_quality_catalog():
    # This integration is configured in production. Missing CI credentials must fail visibly
    # rather than silently skipping the very contract the scheduled job promises to check.
    assert os.environ.get(AA_KEY_ENV), f"{AA_KEY_ENV} must be configured for this contract"
    with requests.Session() as session:
        quality = fetch_quality_index(session)
    assert quality.error is None, quality.error
    # The bar production computes, from the models our lanes run today. No model name is pinned:
    # AA withdrawing one model's index leaves the others.
    routes = yaml.safe_load(LIMITS_PATH.read_text(encoding="utf-8"))["routes"]
    floor, _source = production_floor(lane_incumbent_scores(load_lanes(), routes, quality))
    assert floor is not None, "Artificial Analysis scores none of the models our lanes run"
